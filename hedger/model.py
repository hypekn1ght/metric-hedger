"""Hedge sizing and risk checks with decimal arithmetic."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import time

D = Decimal
ZERO = D(0)
BPS = D(10000)


class HedgeError(Exception):
    """A failure safe to display without exposing connection credentials."""


def decimal(value):
    if isinstance(value, bool):
        raise ValueError("Expected a decimal number")
    number = D(str(value))
    if not number.is_finite():
        raise ValueError("Expected a finite number")
    return number


def positive(value):
    number = decimal(value)
    if number <= 0:
        raise ValueError("Expected a positive number")
    return number


@dataclass(frozen=True)
class LP:
    pair: str
    block: int
    block_time: int
    quote_time: int
    equity_tokens: D
    stable_tokens: D
    equity_price: D
    shares: D
    shares_per_token: D
    value: D
    bins: int


@dataclass(frozen=True)
class Market:
    symbol: str
    observed_at: int
    bids: tuple
    asks: tuple
    tick: D
    lot: D
    min_qty: D
    max_qty: D
    min_price: D
    max_price: D
    active: bool

    @property
    def mid(self):
        return (self.bids[0][0] + self.asks[0][0]) / 2


@dataclass(frozen=True)
class Account:
    quantity: D
    available: D
    equity: D
    average_price: D
    unrealised: D
    funding: D
    open_orders: int
    supported: bool


@dataclass(frozen=True)
class AccountPortfolio:
    positions: dict[str, Account]
    available: D
    equity: D
    funding: D


@dataclass(frozen=True)
class Risk:
    tolerance_usd: D
    alert_exposure_usd: D
    max_short_usd: D
    max_order_usd: D
    min_free_margin_usd: D
    reserve_fraction: D
    max_slippage_bps: D
    max_spread_bps: D
    max_basis_bps: D
    max_data_age_seconds: int


@dataclass(frozen=True)
class Order:
    side: str
    quantity: D
    price: D

    @property
    def reduce_only(self):
        return self.side == "BUY"


@dataclass(frozen=True)
class Decision:
    detail: str
    order: Order | None = None


def round_step(amount, step, rounding=ROUND_FLOOR):
    return (amount / step).to_integral_value(rounding=rounding) * step


def choose_order(lp, market, account, shares_per_unit, risk, now=None, other_pools=()):
    now = int(time.time()) if now is None else now
    pools = (lp, *other_pools)
    for stamp in (market.observed_at, *(t for pool in pools for t in (pool.block_time, pool.quote_time))):
        if not -5 <= now - stamp <= risk.max_data_age_seconds:
            return Decision("Data are stale or clock is out of sync")
    if not market.active:
        return Decision("QFEX instrument is inactive")
    if account.open_orders or not account.supported or account.quantity > 0:
        return Decision("Unexpected QFEX orders, position, or margin mode")

    bid, ask = market.bids[0][0], market.asks[0][0]
    if bid >= ask or (ask - bid) / market.mid * BPS > risk.max_spread_bps:
        return Decision("QFEX spread exceeds the limit")
    qfex_share_price = market.mid / shares_per_unit
    if any(abs(pool.equity_price / pool.shares_per_token / qfex_share_price - 1) * BPS
           > risk.max_basis_bps for pool in pools):
        return Decision("Metric/QFEX price gap exceeds the limit")

    target = sum(pool.shares for pool in pools) / shares_per_unit
    adjustment = target + account.quantity
    if abs(adjustment) * market.mid <= risk.tolerance_usd:
        return Decision("Inside the exposure tolerance")
    if adjustment > 0 and target * market.mid > risk.max_short_usd:
        return Decision("Target short exceeds the notional cap")

    if adjustment > 0:
        price = max(market.min_price, bid * (1 - risk.max_slippage_bps / BPS))
        price = round_step(price, market.tick, ROUND_CEILING)
        depth = sum(size for level, size in market.bids if level >= price)
        side = "SELL"
    else:
        price = min(market.max_price, ask * (1 + risk.max_slippage_bps / BPS))
        price = round_step(price, market.tick)
        depth = sum(size for level, size in market.asks if level <= price)
        side = "BUY"

    if not market.min_price <= price <= market.max_price:
        return Decision("Limit price outside QFEX price bands")
    max_fill_price = market.max_price if side == "SELL" else price
    quantity = round_step(
        min(abs(adjustment), depth, risk.max_order_usd / max_fill_price, market.max_qty),
        market.lot,
    )
    if quantity < market.min_qty or quantity <= 0:
        return Decision("Order below minimum size at the available depth")
    if side == "SELL":
        if (-account.quantity + quantity) * ask > risk.max_short_usd:
            return Decision("Order would exceed the short cap")
        reserve = quantity * max_fill_price * risk.reserve_fraction
        if account.available - reserve < risk.min_free_margin_usd:
            return Decision("Insufficient free margin for the proposed short")
    return Decision("Hedge adjustment", Order(side, quantity, price))
