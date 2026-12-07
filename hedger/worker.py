"""Schedule one hedge decision per symbol per hour on a shared QFEX account."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
import logging
import secrets
import signal
from threading import Event
import time

from .http import send_signal
from .metric import Metric
from .model import D, Decision, HedgeError, choose_order, decimal
from .qfex import QFEX
from .store import Store, writer_lock

LOG = logging.getLogger("hedger")
POSITION_EPSILON = D("0.000000001")


def message(error):
    if isinstance(error, HedgeError):
        return str(error)
    return f"Unexpected {type(error).__name__} while reading or executing"


def fresh(stamp, max_age, now=None):
    now = time.time() if now is None else now
    return -5 <= now - stamp <= max_age


def lp_market_fresh(pools, market, age, now=None):
    return fresh(market.observed_at, age, now) and all(
        fresh(pool.block_time, age, now) and fresh(pool.quote_time, age, now) for pool in pools
    )


def read_inputs(config, readers, qfex, private=True):
    symbols = tuple(asset.symbol for asset in config.assets)
    with ThreadPoolExecutor(max_workers=min(16, sum(len(group) for group in readers.values()) + len(symbols) + 2)) as pool:
        reference = pool.submit(qfex.reference)
        account = pool.submit(qfex.account, symbols) if private else None
        lp_jobs = {symbol: [pool.submit(reader.read) for reader in readers[symbol]] for symbol in symbols}
        ref = reference.result()
        market_jobs = {symbol: pool.submit(qfex.market, symbol, ref) for symbol in symbols}
        books, positions, errors = {}, {}, {}
        for symbol in symbols:
            try:
                books[symbol] = market_jobs[symbol].result()
            except Exception as error:
                errors[symbol] = message(error)
            try:
                positions[symbol] = tuple(job.result() for job in lp_jobs[symbol])
            except Exception as error:
                errors[symbol] = message(error)
        return positions, books, errors, account.result() if account else None


def portfolio_snapshot(config, pools, books, errors, account, now):
    by_symbol = {}
    for asset in config.assets:
        symbol = asset.symbol
        group, market = pools.get(symbol), books.get(symbol)
        position = account.positions[symbol] if account else None
        estimated_value = sum((lp.value for lp in group), D(0)) if group else None
        lp_shares = sum((lp.shares for lp in group), D(0)) if group else None
        hedge = position.quantity * asset.shares_per_unit if position else None
        residual = lp_shares + hedge if lp_shares is not None and hedge is not None else None
        current = bool(group and market and lp_market_fresh(group, market, asset.risk.max_data_age_seconds, now))
        by_symbol[symbol] = {
            "lp_shares": lp_shares, "lp_value": estimated_value,
            "pools": [asdict(lp) for lp in group] if group else [],
            "position": position.quantity if position else None, "qfex_shares": hedge,
            "qfex_mid": market.mid if market else None, "net_shares": residual,
            "net_usd": residual * market.mid / asset.shares_per_unit if residual is not None and market else None,
            "qfex_unrealised": position.unrealised if position else None,
            "qfex_funding": position.funding if position else None,
            "fresh": current, "error": errors.get(symbol),
        }
    complete = all(row["fresh"] for row in by_symbol.values())
    total_lp = sum((row["lp_value"] for row in by_symbol.values()), D(0)) if complete else None
    net = [row["net_usd"] for row in by_symbol.values()]
    combined = total_lp + account.equity if total_lp is not None and account else None
    capital_pnl = combined - config.net_capital_usd if combined is not None and config.net_capital_usd is not None else None
    return {
        "assets": by_symbol, "fresh": complete, "lp_value": total_lp,
        "qfex_equity": account.equity if account else None, "free_margin": account.available if account else None,
        "qfex_funding": account.funding if account else None,
        "combined_equity": combined, "capital_pnl": capital_pnl,
        "gross_residual_usd": sum(map(abs, net), D(0)) if complete and all(v is not None for v in net) else None,
    }


class Worker:
    def __init__(self, config, store, readers, qfex, heartbeat=None, alert_hook=None):
        self.cfg, self.store = config, store
        self.readers, self.qfex = readers, qfex
        self.symbols = tuple(asset.symbol for asset in config.assets)
        self.heartbeat, self.alert_hook = heartbeat, alert_hook
        self.active_alert = None
        self.alert_delivered = False

    def alert(self, detail):
        if detail != self.active_alert:
            self.store.event("warning", detail)
            LOG.warning("%s", json.dumps({"alert": detail}))
            self.active_alert = detail
            self.alert_delivered = False
        if self.alert_hook and not self.alert_delivered:
            try:
                send_signal("Alert endpoint", self.alert_hook, body={"event": "hedger_alert", "detail": detail})
            except HedgeError:
                LOG.warning("Alert endpoint did not confirm receipt")
            else:
                self.alert_delivered = True

    def reconcile(self, pending, account):
        symbol = pending["symbol"]
        if symbol not in account.positions:
            return False
        result = self.qfex.history(pending["client_id"], symbol=symbol)
        if result is None and pending["result"]:
            result = json.loads(pending["result"])
        if result is None:
            return False
        filled, requested = decimal(result["filled"]), decimal(pending["quantity"])
        if (result["side"] != pending["side"] or decimal(result["quantity"]) != requested
                or not 0 <= filled <= requested):
            raise HedgeError(f"{symbol} order history conflicts with the saved intent")
        if filled and result["status"] not in {"FILLED", "CANCELLED", "CANCELLED_STP", "PARTIALLY_FILLED"}:
            raise HedgeError(f"{symbol} returned a fill with an unexpected status")
        signed_fill = filled if pending["side"] == "BUY" else -filled
        expected = decimal(pending["position_before"]) + signed_fill
        position = account.positions[symbol]
        if position.open_orders or abs(position.quantity - expected) > POSITION_EPSILON:
            return False
        self.store.result(pending["client_id"], result, "resolved")
        self.store.event("info", f"{symbol} {result['status']} · {filled} of {requested} filled")
        return True

    def gross_short(self, account, books):
        total = D(0)
        for asset in self.cfg.assets:
            quantity = account.positions[asset.symbol].quantity
            if quantity >= 0:
                continue
            book = books.get(asset.symbol)
            if (book is None or book.bids[0][0] >= book.asks[0][0]
                    or not fresh(book.observed_at, asset.risk.max_data_age_seconds)):
                return None
            total -= quantity * book.asks[0][0]
        return total

    def portfolio_alert(self, data, account):
        alerts = []
        state = account.positions[self.symbols[0]]
        if not state.supported or state.open_orders:
            alerts.append("QFEX subaccount has unexpected positions, orders, or margin mode")
        if data["free_margin"] < self.cfg.risk.min_free_margin_usd:
            alerts.append("QFEX free margin is below the shared floor")
        for asset in self.cfg.assets:
            row = data["assets"][asset.symbol]
            if not row["fresh"]:
                alerts.append(f"{asset.symbol} {row['error'] or 'data are stale'}")
            elif abs(row["net_usd"]) > asset.risk.alert_exposure_usd:
                alerts.append(f"{asset.symbol} residual exposure exceeds threshold")
        if alerts:
            self.alert(" · ".join(alerts))
        else:
            self.active_alert = None

    def run_sample(self):
        pools, books, errors, account = read_inputs(self.cfg, self.readers, self.qfex)
        now = int(time.time())
        data = portfolio_snapshot(self.cfg, pools, books, errors, account, now)
        self.store.sample(data, now)
        LOG.info("%s", json.dumps({
            "fresh": data["fresh"], "gross_residual_usd": str(data["gross_residual_usd"]),
            "free_margin": str(account.available),
        }))

        for pending in self.store.unresolved():
            if not self.reconcile(pending, account):
                self.alert(f"Unresolved {pending['symbol']} order {pending['client_id']}. Portfolio paused.")
                return

        self.portfolio_alert(data, account)
        if data["fresh"] and self.heartbeat:
            try:
                send_signal("Heartbeat endpoint", self.heartbeat)
            except HedgeError:
                LOG.info("Heartbeat endpoint did not acknowledge a fresh snapshot")

        hour = now // 3600
        starting_margin = self.store.initial_margin(hour, account.available)
        projected_additions = D(0)
        projected_reserve = D(0)

        def reduction_first(asset):
            quantity = account.positions[asset.symbol].quantity
            shares = sum((lp.shares for lp in pools.get(asset.symbol, ())), D(0))
            return shares / asset.shares_per_unit + quantity >= 0

        for asset in sorted(self.cfg.assets, key=reduction_first):
            symbol = asset.symbol
            if self.store.cycle_exists(hour, symbol):
                continue
            if self.cfg.paused_path.exists():
                self.store.cycle(hour, "Paused by operator", now, symbol=symbol)
                continue
            if symbol in errors:
                continue  # Retry data acquisition on the next sample.
            group, market = pools[symbol], books[symbol]
            if not lp_market_fresh(group, market, asset.risk.max_data_age_seconds):
                continue
            available = min(account.available, starting_margin - self.store.reserved(hour) - projected_reserve)
            position = replace(account.positions[symbol], available=available)
            decision = choose_order(group[0], market, position, asset.shares_per_unit, asset.risk,
                                    other_pools=group[1:])
            order = decision.order
            reserve = D(0)
            if order and order.side == "SELL":
                gross = self.gross_short(account, books)
                addition = order.quantity * market.asks[0][0]
                if gross is None:
                    decision = Decision("Current portfolio short notional is unavailable")
                elif gross + projected_additions + addition > self.cfg.max_portfolio_short_usd:
                    decision = Decision("Order would exceed the shared short cap")
                else:
                    reserve = order.quantity * market.max_price * asset.risk.reserve_fraction
            if decision.order is None:
                self.store.cycle(hour, decision.detail, now, symbol=symbol)
                continue
            info = f"{order.side} {order.quantity:f} at limit {order.price:f}"
            if self.cfg.mode == "shadow":
                self.store.cycle(hour, f"Shadow · {info}", now, symbol=symbol)
                if order.side == "SELL":
                    projected_additions += addition
                    projected_reserve += reserve
                continue

            client = secrets.token_hex(16)
            self.store.cycle(hour, info, now, symbol=symbol, client_id=client, order=order,
                             position=position.quantity, reserve=reserve)

            def preflight():
                if self.cfg.paused_path.exists():
                    return False
                try:
                    current = self.qfex.account(self.symbols)
                except (HedgeError, OSError):
                    return False
                if any(not current.positions[ticker].supported or current.positions[ticker].open_orders
                       or current.positions[ticker].quantity != account.positions[ticker].quantity
                       for ticker in self.symbols):
                    return False
                if order.side == "SELL" and current.available - reserve < self.cfg.risk.min_free_margin_usd:
                    return False
                return (not self.cfg.paused_path.exists() and int(time.time()) // 3600 == hour
                        and lp_market_fresh(group, market, asset.risk.max_data_age_seconds)
                        and (order.side == "BUY" or self.gross_short(current, books) is not None))

            try:
                result = self.qfex.submit(order, client, preflight, symbol=symbol)
                if result is None:
                    self.store.result(client, {"status": "LOCAL_PRECHECK", "filled": "0"}, "resolved")
                    self.store.event("info", f"{symbol} order skipped by the final preflight")
                    continue
                self.store.observed(client, result)
                account = self.qfex.account(self.symbols)
                pending, = self.store.unresolved()
                if not self.reconcile(pending, account):
                    self.alert(f"Awaiting reconciliation for {symbol} order {client}")
                    return
            except Exception as error:
                self.alert(f"{symbol} order {client} is unresolved. {message(error)}")
                return


def run(config, once=False, heartbeat=None, alert_hook=None):
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    readers = {asset.symbol: tuple(Metric(pool) for pool in asset.pools) for asset in config.assets}
    with writer_lock(config.state_dir), Store(config.state_dir, config.identity,
                                                legacy_identities=config.legacy_identities) as store:
        qfex = QFEX(config.qfex, read_only=config.mode == "shadow")
        worker = Worker(config, store, readers, qfex, heartbeat, alert_hook)
        while not stop.is_set():
            start = time.monotonic()
            try:
                worker.run_sample()
            except Exception as error:
                worker.alert(message(error))
                if once:
                    raise HedgeError(message(error)) from None
            if once:
                return
            stop.wait(max(1, config.sample_seconds - (time.monotonic() - start)))
