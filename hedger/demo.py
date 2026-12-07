"""Seed a terminal dashboard with simulated multi-asset positions."""
from types import SimpleNamespace
import math
import time

from .model import Account, AccountPortfolio, D, LP, Market
from .store import Store, writer_lock
from .worker import portfolio_snapshot

DEMO_IDENTITY = "simulated-multi-asset"


def seed(directory):
    now = int(time.time())
    specs = (
        ("CRCL-USD", "CRCLB/USDT", D("50.15"), D("2881.23"), D(48), D("50.125"), 100),
        ("TSLA-USD", "TSLAB/USDT", D("321.42"), D("2380.60"), D(7), D("7.250"), 64),
    )
    config = SimpleNamespace(
        assets=tuple(SimpleNamespace(symbol=spec[0], shares_per_unit=D(1),
                                     risk=SimpleNamespace(max_data_age_seconds=75)) for spec in specs),
        net_capital_usd=D(13400),
    )
    with writer_lock(directory), Store(directory, DEMO_IDENTITY) as store:
        if store.read_dashboard(1)["samples"]:
            return
        for index in range(36):
            stamp = now - (35 - index) * 60
            pools, books, positions = {}, {}, {}
            for symbol, pair, price, stable, base_qty, final_short, bins in specs:
                movement = D(str(round(math.sin(index / 6) + index / 15, 3)))
                qty = base_qty + movement * (D(2) if symbol == "CRCL-USD" else D("0.13"))
                short = final_short if index >= 19 else final_short - (D("1.75") if symbol == "CRCL-USD" else D(".64"))
                pools[symbol] = (LP(pair, 135486151 + index, stamp, stamp, qty, stable,
                                    price, qty, D(1), qty * price + stable, bins),)
                books[symbol] = Market(symbol, stamp, ((price - D(".02"), D(100)),),
                                       ((price + D(".02"), D(120)),), D(".01"), D(".001"),
                                       D(".01"), D(1000), D(1), D(2000), True)
                positions[symbol] = Account(-short, D("1820.40"), D("3115.20"), price, D("8.27"), D(".24"), 0, True)
            account = AccountPortfolio(positions, D("1820.40"), D("3115.20"), D(".48"))
            store.sample(portfolio_snapshot(config, pools, books, {}, account, stamp), stamp)
        store.cycle(now // 3600, "Shadow · SELL 1.750 at limit 50.07", now, symbol="CRCL-USD")
        store.cycle(now // 3600, "Inside the exposure tolerance", now, symbol="TSLA-USD")
        store.event("info", "Simulated LPs and QFEX positions")
