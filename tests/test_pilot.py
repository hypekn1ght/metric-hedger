from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from hedger.config import load
from hedger.model import Account, AccountPortfolio, D, LP, Market, Order
from hedger.pilot import run_pilot


class PilotTests(unittest.TestCase):
    def setUp(self):
        now = int(time.time())
        self.config = load(Path(__file__).resolve().parents[1] / "config.multi.example.toml")
        self.symbol = "CRCL-USD"
        self.book = Market(self.symbol, now, ((D(50), D(5)),), ((D("50.01"), D(5)),),
                           D(".01"), D(".001"), D(".1"), D(5), D(35), D(65), True)
        self.pool = LP("CRCLB/USDT", 1, now, now, D(50), D(2800), D(50), D(50), D(1), D(5300), 100)
        self.risk = replace(self.config.assets[0].risk, max_order_usd=D(".1") * self.book.max_price,
                            min_free_margin_usd=D(0))
        self.position = Account(D(0), D(30), D(30), D(0), D(0), D(0), 0, True)
        self.api = Mock(environment="prod", trade_url="wss://trade.qfex.com/", read_only=False, account_id="fixture")
        self.api.reference.return_value = {self.symbol: {"order_time_in_force": ["IOC", "FOK"]}}
        self.api.market.return_value = self.book
        self.api.authenticated_trade_connection.side_effect = self.connect
        self.api.account.side_effect = lambda _: AccountPortfolio({self.symbol: self.position}, D(30), D(30), D(0))
        self.api.send_authenticated_order.side_effect = self.send
        self.api.history.side_effect = lambda client, **_: self.history.get(client)
        self.api.get.side_effect = lambda path, params, private: {
            "data": [self.trades[params["exchange_order_id"]]] if path == "/user/trade" else [],
        }
        self.history, self.trades, self.sends = {}, {}, []
        self.drop_opening_receipt = False

    @contextmanager
    def connect(self, deadline):
        yield object()

    def plan(self, *_):
        return Order("SELL", D(".1"), D("49.93")), (self.pool,), self.book, self.risk, self.position

    def send(self, connection, order, client_id, deadline, *, symbol, time_in_force):
        self.assertEqual(time_in_force, "FOK")
        self.assertLessEqual(deadline - time.monotonic(), 5)
        self.assertEqual(order.reduce_only, order.side == "BUY")
        self.assertEqual(order.quantity, D(".1"))
        self.sends.append(order.side)
        filled = D(0) if len(self.sends) == 2 else order.quantity
        self.position = replace(self.position, quantity=self.position.quantity + (filled if order.reduce_only else -filled))
        if self.drop_opening_receipt and order.side == "SELL":
            raise OSError("fixture disconnected after fill")
        result = {"status": "FILLED" if filled else "CANCELLED", "filled": filled, "quantity": order.quantity,
                  "side": order.side, "venue_id": client_id}
        self.history[client_id] = result
        self.trades[client_id] = {"order_id": client_id, "symbol": symbol, "quantity": filled, "price": order.price,
                                  "fee": D(".001"), "realised_pnl_change": D(0)}
        return result

    def test_unattended_buyback_retries_and_restart_never_resends(self):
        with TemporaryDirectory() as folder, patch("hedger.pilot.plan", self.plan), patch("hedger.pilot.time.sleep"), \
                patch("builtins.input", side_effect=AssertionError("Unexpected confirmation prompt")):
            report = Mock()
            self.assertEqual(run_pilot(self.config, Path(folder), report, api=self.api), 0)
            self.assertEqual(self.sends, ["SELL", "BUY", "BUY"])
            self.assertEqual(self.position.quantity, 0)
            self.assertEqual(report.call_args.args, ("closed",))
            self.assertEqual(run_pilot(self.config, Path(folder), report, api=self.api), 0)
            self.assertEqual(self.sends, ["SELL", "BUY", "BUY"])

    def test_unconfirmed_opening_receipt_still_unwinds_observed_position(self):
        self.drop_opening_receipt = True
        with TemporaryDirectory() as folder, patch("hedger.pilot.plan", self.plan), patch("hedger.pilot.time.sleep"), \
                patch("builtins.input", side_effect=AssertionError("Unexpected reconciliation prompt")):
            report = Mock()
            self.assertEqual(run_pilot(self.config, Path(folder), report, api=self.api), 1)
            self.assertEqual(self.sends, ["SELL", "BUY", "BUY"])
            self.assertEqual(self.position.quantity, 0)
            self.assertEqual(report.call_args.args, ("flat_receipt_pending",))
