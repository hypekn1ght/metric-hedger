"""Run one capped CRCL production pilot and unwind its test exposure."""

from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from itertools import count
import json
import logging
import secrets
from types import SimpleNamespace
import time

from websockets.exceptions import WebSocketException

from .metric import Metric
from .model import BPS, D, HedgeError, Order, ROUND_CEILING, choose_order, decimal, round_step
from .qfex import QFEX
from .store import Store, writer_lock
from .worker import Worker, lp_market_fresh, read_inputs

SYMBOL = "CRCL-USD"
CAP = D("10")
REPRICE_LIMIT = D("0.01")
MAX_TAKER_FEE = D("0.001")
PILOT_QUANTITY = D("0.1")
RETRY_ERRORS = (HedgeError, OSError, WebSocketException)
LOG = logging.getLogger("hedger.pilot")


def plan(config, api):
    asset, = config.assets
    if asset.symbol != SYMBOL:
        raise HedgeError("The live test is configured for CRCL-USD.")
    readers = {SYMBOL: tuple(Metric(pool) for pool in asset.pools)}
    pools, books, errors, portfolio = read_inputs(config, readers, api)
    if SYMBOL in errors:
        raise HedgeError(errors[SYMBOL])
    position = portfolio.positions[SYMBOL]
    if position.quantity != 0:
        raise HedgeError("The approved pilot is a first small hedge from a flat subaccount.")
    group, book = pools[SYMBOL], books[SYMBOL]
    quantity = round_step(book.min_qty, book.lot, ROUND_CEILING)
    worst_notional = quantity * book.max_price
    worst_cost = worst_notional * (1 + MAX_TAKER_FEE)
    if worst_cost > CAP or worst_notional > config.max_portfolio_short_usd:
        raise HedgeError("The minimum eligible order exceeds the pilot cap.")
    if position.available < worst_cost:
        raise HedgeError(f"The pilot needs {worst_cost:.4f} USDC of available margin to reserve the order and fee.")
    risk = replace(asset.risk, max_order_usd=worst_notional, min_free_margin_usd=D(0))
    decision = choose_order(group[0], book, position, asset.shares_per_unit, risk, other_pools=group[1:])
    if decision.order is None or decision.order.side != "SELL":
        raise HedgeError(f"The hedge engine declined this order. {decision.detail}.")
    if quantity > decision.order.quantity:
        raise HedgeError("The approved minimum order no longer fits available depth.")
    return Order("SELL", quantity, decision.order.price), group, book, risk, position


def plan_buyback(config, api, quantity=PILOT_QUANTITY):
    asset, = config.assets
    if asset.symbol != SYMBOL:
        raise HedgeError("The live test is configured for CRCL-USD.")
    risk = asset.risk
    position = api.account((SYMBOL,)).positions[SYMBOL]
    book = api.market(SYMBOL)
    if position.quantity != -quantity or position.open_orders or not position.supported:
        raise HedgeError(f"Expected {quantity:f} units short with no other positions or orders. "
                         f"QFEX reports {position.quantity:+f} units, open-order flags {position.open_orders}, "
                         f"and supported margin and positions {position.supported}.")
    return buyback_order(book, risk, quantity), (), book, risk, position


def buyback_order(book, risk, quantity):
    if not book.active or not lp_market_fresh((), book, risk.max_data_age_seconds):
        raise HedgeError("The CRCL-USD book is inactive or stale.")
    bid, ask = book.bids[0][0], book.asks[0][0]
    if bid >= ask or (ask - bid) / book.mid * BPS > risk.max_spread_bps:
        raise HedgeError("The CRCL-USD spread exceeds the configured limit.")
    price = round_step(min(book.max_price, ask * (1 + risk.max_slippage_bps / BPS)), book.tick)
    depth = sum(size for level, size in book.asks if level <= price)
    if not book.min_price <= price <= book.max_price or depth < quantity:
        raise HedgeError("There is insufficient eligible ask depth for the buyback.")
    if not book.min_qty <= quantity <= book.max_qty or round_step(quantity, book.lot) != quantity:
        raise HedgeError("The pilot short does not fit the exchange's current order size rules.")
    if quantity * price * (1 + MAX_TAKER_FEE) > CAP:
        raise HedgeError("The buyback exceeds the 10 USDC cap including the fee reserve.")
    return Order("BUY", quantity, price)


def closeout_report(api, store, opening, report):
    closing = store.read_dashboard()["order"]
    results = [json.loads(row["result"]) for row in (opening, closing)]
    position = api.account((SYMBOL,)).positions[SYMBOL]
    opened, closed = (decimal(result["filled"]) for result in results)
    details = {"position": str(position.quantity), "open_orders": position.open_orders,
               "opened": str(opened), "closed": str(closed)}
    if position.quantity or position.open_orders or not position.supported or opened != closed:
        report("remaining_short", **details)
        print(f"Remaining position · {position.quantity:+f} units · {position.open_orders} open orders.")
        return 1
    print("Pilot position · 0 units · 0 open orders.", flush=True)
    report("checking_costs", **details)
    for row, result in zip((opening, closing), results):
        if result.get("venue_id"):
            continue
        try:
            receipt = api.history(row["client_id"], symbol=SYMBOL)
        except RETRY_ERRORS:
            receipt = None
        if (receipt is None or not receipt.get("venue_id") or receipt["side"] != result["side"]
                or decimal(receipt["filled"]) != decimal(result["filled"])):
            report("flat_receipt_pending", **details)
            return 1
        result.update(receipt)
    try:
        fills = []
        for result, quantity in zip(results, (opened, closed)):
            order_id = result["venue_id"]
            for attempt in range(6):
                rows = api.get("/user/trade", {"exchange_order_id": order_id, "symbol": SYMBOL}, private=True)["data"] or []
                matches = [row for row in rows if row["order_id"] == order_id and row["symbol"] == SYMBOL]
                if sum(decimal(row["quantity"]) for row in matches) == quantity:
                    fills.append(matches)
                    break
                if attempt < 5:
                    time.sleep(2)
            else:
                raise HedgeError("QFEX trade history has not returned all pilot fills.")
        open_avg, close_avg = (
            sum(decimal(row["price"]) * decimal(row["quantity"]) for row in group) / quantity
            for group, quantity in zip(fills, (opened, closed))
        )
        fees = sum(decimal(row["fee"]) for group in fills for row in group)
        gross = (open_avg - close_avg) * closed
        details.update(open_price=str(open_avg), close_price=str(close_avg), gross_price_pnl=str(gross),
                       trade_fees=str(fees), realised_pnl_reported=str(sum(
                           decimal(row["realised_pnl_change"]) for group in fills for row in group)))
        print(f"Pilot price P&L · {details['gross_price_pnl']} USDC · QFEX fee field total {fees:f}.")
        start, end = opening["created_at"], closing["created_at"]
        funding = api.get("/executions", {
            "execution_type": "funding", "symbol": SYMBOL, "limit": 100,
            "start_time": datetime.fromtimestamp(start - 1, timezone.utc).isoformat(),
            "end_time": datetime.fromtimestamp(end + 2, timezone.utc).isoformat(),
        }, private=True)["data"] or []
        if len(funding) == 100:
            raise HedgeError("The pilot funding history exceeded one page.")
        matching = [row for row in funding if row["execution_type"].lower() == "funding" and row["symbol"] == SYMBOL]
        funding_amount = sum(decimal(row["amount"]) for row in matching)
        details.update(funding_records=len(matching), funding_amount=str(funding_amount))
        if not matching and all(decimal(row["fee"]) >= 0 for group in fills for row in group):
            details["net_hedge_pnl"] = str(gross - fees)
        print(f"Pilot funding · {details['funding_amount']} in {len(matching)} QFEX funding records.")
    except (HedgeError, OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        details["cost_check_error"] = str(error) if isinstance(error, HedgeError) else type(error).__name__
        print(f"Cost history incomplete · {details['cost_check_error']}.")
    report("closed", **details)
    return 0


def poll_reconciliation(worker, store, api, report):
    for attempt in range(6):
        pending, = store.unresolved()
        with suppress(TimeoutError, OSError):
            if worker.reconcile(pending, api.account((SYMBOL,))):
                order = store.read_dashboard()["order"]
                result = json.loads(order["result"])
                filled = D(str(result["filled"]))
                report("filled" if filled > 0 else "no_fill", venue_status=result["status"],
                       filled=str(filled), client_id=order["client_id"])
                print(f"\nProduction result · {result['status']} · {filled:f} of {order['quantity']} units filled.")
                print("QFEX position reconciliation passed.")
                return 0 if filled > 0 else 1
        if attempt < 5:
            time.sleep(2)
    report("unresolved")
    print("Production outcome is unresolved. This session can keep checking the saved order.")
    return None


def filled(row):
    return decimal(json.loads(row["result"])["filled"]) if row else decimal(0)


def latest(store):
    return store.read_dashboard()["order"]


def execute(store, api, ws, deadline, order, position, report):
    now = int(time.time())
    client_id = secrets.token_hex(16)
    store.cycle(now // 3600, f"Round-trip {order.side} {order.quantity:f} at {order.price:f}",
                now, symbol=SYMBOL, client_id=client_id, order=order, position=position.quantity)
    report("checking_order", side=order.side, quantity=str(order.quantity), price=str(order.price), client_id=client_id)
    print(f"Submitting {order.side} {order.quantity:f} {SYMBOL} with limit {order.price:f}.", flush=True)
    try:
        result = api.send_authenticated_order(ws, order, client_id, deadline, symbol=SYMBOL, time_in_force="FOK")
    except Exception:
        print("Order response interrupted. Looking up the saved order ID before any other submission.", flush=True)
    else:
        store.observed(client_id, result)


def fresh_order(proposed, deadline):
    _, group, market, risk, _ = proposed
    return time.monotonic() < deadline and lp_market_fresh(group, market, risk.max_data_age_seconds)


def execute_worker_open(config, store, api, ws, deadline, proposed, report):
    expected, pools, market, risk, _ = proposed
    asset, = config.assets
    settings = replace(config, mode="live", assets=(replace(asset, risk=risk),),
                       risk=replace(config.risk, min_free_margin_usd=risk.min_free_margin_usd),
                       max_portfolio_short_usd=CAP)

    def submit(order, client_id, preflight, *, symbol):
        if (symbol != SYMBOL or order != expected or not preflight()
                or not fresh_order(proposed, deadline)):
            return None
        report("checking_order", side=order.side, quantity=str(order.quantity), price=str(order.price),
               client_id=client_id, via_worker=True)
        print(f"Hourly worker submitting {order.side} {order.quantity:f} {SYMBOL} at limit {order.price:f}.", flush=True)
        return api.send_authenticated_order(ws, order, client_id, deadline, symbol=symbol, time_in_force="FOK")

    venue = SimpleNamespace(reference=dict, market=lambda *_: market, account=api.account,
                            history=api.history, submit=submit)
    readers = {SYMBOL: tuple(SimpleNamespace(read=lambda lp=lp: lp) for lp in pools)}
    Worker(settings, store, readers, venue).run_sample()
    if latest(store) is None:
        raise HedgeError("The hourly worker declined the pilot opening. QFEX received no order.")


def wait_for_order(store, api, report):
    config = SimpleNamespace(assets=(SimpleNamespace(symbol=SYMBOL),))
    worker = Worker(config, store, {}, api)
    while store.unresolved():
        try:
            if poll_reconciliation(worker, store, api, report) is not None:
                return
        except RETRY_ERRORS as error:
            report("order_reconciliation_retry", reason=str(error) if isinstance(error, HedgeError) else type(error).__name__)
        try:
            position = api.account((SYMBOL,)).positions[SYMBOL]
        except RETRY_ERRORS:
            time.sleep(2)
            continue
        pending, = store.unresolved()
        quantity = decimal(pending["quantity"])
        before = decimal(pending["position_before"])
        expected = before - quantity if pending["side"] == "SELL" else before + quantity
        if position.supported and position.open_orders == 0 and position.quantity == expected:
            store.result(pending["client_id"], {"status": "POSITION_CONFIRMED", "filled": quantity,
                        "quantity": quantity, "side": pending["side"]}, "resolved")
            report("fill_inferred_from_position", side=pending["side"], quantity=str(quantity))
            return
        time.sleep(2)


def open_short(config, api, store, report):
    state = api.account((SYMBOL,)).positions[SYMBOL]
    if state.quantity or state.open_orders or not state.supported or state.available <= 0:
        raise HedgeError("The pilot requires a funded flat subaccount with zero open orders.")

    for _ in range(3):
        opening, _, market, risk, _ = plan(config, api)
        if opening.quantity != PILOT_QUANTITY:
            raise HedgeError("The current venue minimum differs from the 0.1-unit pilot size.")
        closing = buyback_order(market, risk, opening.quantity)
        deadline = time.monotonic() + 40
        with api.authenticated_trade_connection(deadline) as connection:
            proposed = plan(config, api)
            order, _, market, risk, _ = proposed
            close_now = buyback_order(market, risk, order.quantity)
            if (order.quantity != opening.quantity or not fresh_order(proposed, deadline)
                    or abs(order.price - opening.price) / opening.price >= REPRICE_LIMIT
                    or abs(close_now.price - closing.price) / closing.price >= REPRICE_LIMIT):
                continue
            execute_worker_open(config, store, api, connection, deadline, proposed, report)
        return
    raise HedgeError("The opening quote moved outside the pilot tolerance. QFEX received no order.")


def close_short(config, api, store, quantity, report):
    retries = 0
    while True:
        deadline = time.monotonic() + 40
        try:
            with api.authenticated_trade_connection(deadline) as connection:
                proposed = plan_buyback(config, api, quantity)
                order, _, _, _, position = proposed
                if not fresh_order(proposed, deadline):
                    raise HedgeError("Buyback quote expired before submission.")
                execute(store, api, connection, deadline, order, position, report)
                return True
        except RETRY_ERRORS as error:
            if store.unresolved():
                return True
            report("close_waiting", reason=str(error) if isinstance(error, HedgeError) else type(error).__name__)
            try:
                current = api.account((SYMBOL,)).positions[SYMBOL]
            except RETRY_ERRORS:
                pass
            else:
                if current.supported and current.quantity == 0 and current.open_orders == 0:
                    report("flat_without_close_receipt", position="0", open_orders=0)
                    return False
            retries += 1
            time.sleep(min(2 * retries, 15))


def run_pilot(config, root, report=None, *, api=None):
    if (config.mode != "shadow" or tuple(asset.symbol for asset in config.assets) != (SYMBOL,)
            or config.qfex.get("environment", "prod") != "prod"):
        raise HedgeError("The capped pilot requires a CRCL-only production shadow configuration.")
    if root.resolve() == config.state_dir.resolve():
        raise HedgeError("Use a separate state directory for the capped pilot receipts.")
    api = QFEX(config.qfex) if api is None else api
    if api.environment != "prod" or api.read_only or api.trade_url != "wss://trade.qfex.com/":
        raise HedgeError("The pilot requires the production trade connection.")
    if report is None:
        def report(phase, **details):
            LOG.info("%s", json.dumps({"phase": phase, **details}))

    identity = hashlib.sha256(f"qfex-prod-worker-round-trip:{api.account_id}".encode()).hexdigest()
    directory = root / "worker-round-trip-ledgers" / identity
    with writer_lock(directory), Store(directory / "opening", identity) as opening:
        if latest(opening) is None:
            if config.paused_path.exists():
                raise HedgeError("The operator pause blocks a new pilot opening.")
            if "FOK" not in api.reference().get(SYMBOL, {}).get("order_time_in_force", ()):
                raise HedgeError("QFEX does not currently list fill-or-kill for CRCL-USD.")
            open_short(replace(config, state_dir=directory / "opening"), api, opening, report)
        wait_for_order(opening, api, report)
        opening_record = latest(opening)
        quantity = filled(opening_record)
        if not quantity:
            position = api.account((SYMBOL,)).positions[SYMBOL]
            if position.quantity or position.open_orders or not position.supported:
                raise HedgeError("The zero-fill opening did not reconcile to an empty subaccount.")
            report("opening_no_fill", position="0", open_orders=0)
            return 1

        for attempt in count(1):
            with Store(directory / f"closing-{attempt}", identity) as closing:
                wait_for_order(closing, api, report)
                if filled(latest(closing)):
                    return closeout_report(api, closing, opening_record, report)
                if latest(closing) is not None:
                    continue
                if not close_short(config, api, closing, quantity, report):
                    return 1
                wait_for_order(closing, api, report)
                if filled(latest(closing)):
                    return closeout_report(api, closing, opening_record, report)
            time.sleep(2)
