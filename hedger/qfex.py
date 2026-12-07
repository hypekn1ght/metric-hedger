"""QFEX REST snapshots and one-request order-entry sessions."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode

from websockets.sync.client import connect

from .config import credential
from .http import get_json
from .model import Account, AccountPortfolio, D, HedgeError, Market, decimal, positive

ENVIRONMENTS = {
    "prod": ("https://api.qfex.com", "wss://trade.qfex.com/"),
    "uat": ("https://api.qfex.io", "wss://trade.qfex.io/"),
}
API_VERSION = "2026-10-29"

NO_FILL_STATES = {
    "CANCELLED", "CANCELLED_STP", "REJECTED", "INVALID_ORDER_TYPE", "BAD_SYMBOL",
    "PRICE_LESS_THAN_MIN_PRICE", "PRICE_GREATER_THAN_MAX_PRICE", "FAILED_MARGIN_CHECK",
    "INVALID_TICK_SIZE_PRECISION_PRICE", "INVALID_TICK_SIZE_PRECISION_QUANTITY",
    "QUANTITY_LESS_THAN_MIN_QUANTITY", "QUANTITY_GREATER_THAN_MAX_QUANTITY",
    "INVALID_TIME_IN_FORCE", "REJECTED_WOULD_BREACH_MAX_NOTIONAL", "REJECTED_MARKET_CLOSED",
    "REJECTED_FAILED_TO_PROCESS", "RATE_LIMITED", "REJECTED_TOO_MANY_OPEN_ORDERS",
    "REJECTED_OPEN_INTEREST_LIMIT",
}


def sign(public_key, secret_key):
    nonce = secrets.token_hex(16)
    now = int(time.time())
    sig = hmac.new(secret_key.encode(), f"{nonce}:{now}".encode(), hashlib.sha256).hexdigest()
    return {"public_key": public_key, "nonce": nonce, "unix_ts": now, "signature": sig}


def headers(auth):
    return {
        "x-qfex-public-key": auth["public_key"], "x-qfex-nonce": auth["nonce"],
        "x-qfex-timestamp": str(auth["unix_ts"]), "x-qfex-hmac-signature": auth["signature"],
    }


def levels(data, reverse=False):
    rows = [(positive(price), decimal(qty)) for price, qty in data]
    return tuple(sorted((row for row in rows if row[1] > 0), reverse=reverse))


class QFEX:
    def __init__(self, config, private=True, *, read_only=False):
        self.symbol = config.get("symbol")
        self.account_id = config["account_id"]
        self.environment = config.get("environment", "prod")
        try:
            self.rest_url, self.trade_url = ENVIRONMENTS[self.environment]
        except KeyError:
            raise ValueError("QFEX environment must be prod or uat") from None
        self.read_only = read_only
        self.public_key = self.secret_key = ""
        if private:
            self.public_key = credential("qfex-public-key", config.get("public_key_file"))
            self.secret_key = credential("qfex-secret-key", config.get("secret_key_file"))
            if not self.public_key or not self.secret_key:
                raise ValueError("QFEX credential files are empty")

    def get(self, path, params=None, private=False):
        request_headers = {}
        if private:
            if not self.secret_key:
                raise HedgeError("QFEX account credentials are unavailable")
            request_headers.update(headers(sign(self.public_key, self.secret_key)))
            if self.account_id is not None:
                request_headers["x-qfex-requested-account-id"] = self.account_id
        query = urlencode({"api_version": API_VERSION, **(params or {})})
        return get_json(f"QFEX {path}", f"{self.rest_url}{path}?{query}", request_headers)

    def reference(self):
        return {row["symbol"]: row for row in self.get("/refdata")["data"]}

    def market(self, symbol=None, reference=None):
        symbol = symbol or self.symbol
        meta = (self.reference() if reference is None else reference).get(symbol)
        if meta is None:
            raise HedgeError("QFEX ticker was absent from reference data")
        if meta["product_category"] != "EQUITY" or meta["quote_asset"] != "USD" or meta["margin_asset"] != "USDC":
            raise HedgeError("QFEX instrument is outside the USD equity configuration")
        depth = self.get(f"/md/orderbook/{symbol}")
        if depth["ticker_id"] != symbol or not depth["bids"] or not depth["asks"]:
            raise HedgeError("QFEX order book is unavailable")
        bids, asks = levels(depth["bids"], reverse=True), levels(depth["asks"])
        if not bids or not asks:
            raise HedgeError("QFEX order book has no executable levels")
        return Market(
            symbol, int(depth["timestamp"]) // 1000, bids, asks,
            positive(meta["tick_size"]), positive(meta["lot_size"]),
            positive(meta["min_quantity"]), positive(meta["max_quantity"]),
            positive(meta["min_price"]), positive(meta["max_price"]),
            meta["status"] == "ACTIVE" and "IOC" in meta["order_time_in_force"] and "LIMIT" in meta["order_types"]
            and not meta["isolated_only"],
        )

    def account_balances(self):
        return self.get("/user/subaccounts/balance", private=True)["accounts"] or []

    def account(self, symbols=None):
        managed = set(symbols) if symbols is not None else {self.symbol}
        response = self.get("/user/positions", private=True)
        positions = response["positions"] or []
        rows = {row["symbol"]: row for row in positions}
        if len(rows) != len(positions):
            raise HedgeError("QFEX returned multiple positions for one ticker")
        open_orders = sum(int(item["open_orders"]) for item in positions)
        balance = response["balance"]
        open_orders += int(decimal(balance["order_margin"]) > 0)
        supported = decimal(balance.get("isolated_equity", 0)) == 0
        for symbol, row in rows.items():
            position = decimal(row["position"])
            if position and (symbol not in managed or position > 0 or row.get("margin_mode", "").lower() != "cross"):
                supported = False
            if symbol in managed and row.get("margin_mode", "").lower() == "isolated":
                supported = False

        selected = [item for item in self.account_balances() if item["account_id"] == self.account_id]
        if len(selected) != 1:
            raise HedgeError("QFEX balance response did not confirm the configured account UUID. "
                             "Select the account this API key was created for.")
        if selected[0]["is_master"] and not self.read_only:
            raise HedgeError("QFEX identified this UUID as the primary account. Live mode requires a subaccount.")
        equity = decimal(selected[0]["equity"])
        available = min(decimal(balance["available_balance"]), decimal(selected[0]["available_balance"]))
        funding = decimal(balance["net_funding"])
        by_symbol = {}
        for symbol in managed:
            row = rows.get(symbol, {})
            by_symbol[symbol] = Account(
                decimal(row.get("position", 0)), available, equity,
                decimal(row.get("average_price", 0)), decimal(row.get("unrealised_pnl", 0)),
                decimal(row.get("net_funding", 0)), open_orders, supported,
            )
        if symbols is None:
            position = by_symbol[self.symbol]
            return Account(position.quantity, available, equity, position.average_price,
                           decimal(balance["unrealised_pnl"]), funding, open_orders, supported)
        return AccountPortfolio(by_symbol, available, equity, funding)

    def history(self, client_id, *, symbol=None):
        symbol = symbol or self.symbol
        rows = self.get("/user/historic-orders", {
            "symbol": symbol, "client_order_id": client_id, "limit": 10,
        }, private=True)["data"] or []
        matching = [x for x in rows if x["symbol"] == symbol and x["client_order_id"] == client_id]
        if len(matching) > 1:
            raise HedgeError("QFEX found multiple orders for the client order ID")
        if matching:
            row = matching[0]
            return {
                "status": row["terminal_status"], "filled": decimal(row["filled_qty"]),
                "side": row["side"], "quantity": decimal(row["quantity"]),
                "avg_price": decimal(row["avg_price"]) if row["avg_price"] is not None else None,
                "venue_id": row["order_id"],
            }
        return None

    @contextmanager
    def authenticated_trade_connection(self, deadline):
        with connect(self.trade_url, additional_headers=headers(sign(self.public_key, self.secret_key)),
                     open_timeout=8, close_timeout=2) as ws:
            ws.send(json.dumps({"type": "auth", "params": {
                "hmac": sign(self.public_key, self.secret_key), "account_id": self.account_id,
            }}))
            while True:
                message = receive(ws, deadline)
                if message.get("authenticated") is True:
                    break
                if "err" in message or message.get("authenticated") is False:
                    raise HedgeError("QFEX trading WebSocket authentication failed")
            yield ws

    def verify_trade_connection(self):
        with self.authenticated_trade_connection(time.monotonic() + 20):
            pass

    def submit(self, order, client_id, preflight=lambda: True, *, symbol=None):
        if self.read_only:
            raise HedgeError("QFEX read-only connection cannot submit orders")
        deadline = time.monotonic() + 20
        with self.authenticated_trade_connection(deadline) as ws:
            if not preflight() or time.monotonic() >= deadline:
                return None
            return self.send_authenticated_order(ws, order, client_id, deadline, symbol=symbol)

    def send_authenticated_order(self, ws, order, client_id, deadline, *, symbol=None, time_in_force="IOC"):
        if self.read_only:
            raise HedgeError("QFEX read-only connection cannot submit orders")
        if time_in_force not in {"IOC", "FOK"}:
            raise HedgeError("QFEX hedging orders must execute immediately or expire")
        symbol = symbol or self.symbol
        params = {
            "symbol": symbol, "side": order.side, "order_type": "LIMIT", "order_time_in_force": time_in_force,
            "quantity": order.quantity, "price": order.price, "reduce_only": order.reduce_only,
            "client_order_id": client_id,
        }
        # Use Decimal JSON number literals without floating-point conversion.
        encoded = "{" + ",".join(
            json.dumps(k) + ":" + (format(v, "f") if isinstance(v, D) else json.dumps(v))
            for k, v in params.items()
        ) + "}"
        if time.monotonic() >= deadline:
            raise HedgeError("QFEX order submission window expired")
        ws.send('{"type":"add_order","params":' + encoded + '}')
        while True:
            message = receive(ws, deadline)
            row = message.get("order_response")
            if not row or row.get("client_order_id") != client_id:
                if "err" in message:
                    raise HedgeError("QFEX returned an uncorrelated order error")
                continue
            if row.get("symbol") != symbol or row.get("status") == "ACK":
                continue
            status = row["status"]
            if status != "FILLED" and status not in NO_FILL_STATES:
                raise HedgeError("QFEX returned an unrecognized order state")
            remaining = row.get("quantity_remaining")
            if status in {"FILLED", "CANCELLED", "CANCELLED_STP"} and remaining is None:
                raise HedgeError("QFEX omitted the order remainder")
            filled = order.quantity - decimal(remaining) if status in {"FILLED", "CANCELLED", "CANCELLED_STP"} else D(0)
            return {
                "status": status, "filled": filled, "side": order.side, "quantity": order.quantity,
                "avg_price": None, "venue_id": row.get("order_id"),
            }


def receive(ws, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HedgeError("QFEX trading response timed out")
    return json.loads(ws.recv(timeout=remaining), parse_float=D)
