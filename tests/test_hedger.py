from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sqlite3
import time
import unittest

from hedger.config import load
from hedger.dashboard import sparkline
from hedger.model import Account, AccountPortfolio, HedgeError, LP, Market, Order, Risk, choose_order
from hedger.qfex import QFEX
from hedger.store import Store, writer_lock
from hedger.worker import Worker


def state(now):
    lp = LP("CRCLB/USDT", 123, now, now, D(51), D(2800), D("50.05"), D(51), D(1), D(5350), 100)
    market = Market("CRCL-USD", now, ((D(50), D(5)), (D("49.90"), D(22))),
                    ((D("50.02"), D(50)),), D(".01"), D(".001"), D(".01"), D(100), D(35), D(65), True)
    account = Account(D(-48), D(3000), D(4000), D(50), D(0), D(0), 0, True)
    risk = Risk(D(20), D(200), D(4000), D(300), D(1000), D(1), D(15), D(35), D(100), 75)
    return lp, market, account, risk


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.lp, self.market, self.account, self.risk = state(self.now)

    def order(self, **kwargs):
        return choose_order(kwargs.get("lp", self.lp), kwargs.get("market", self.market),
                            kwargs.get("account", self.account), D(1), self.risk, self.now)

    def test_hedge_sizes_by_exposure(self):
        self.assertEqual(self.order().order, Order("SELL", D(3), D("49.93")))
        buy = self.order(account=replace(self.account, quantity=D(-52))).order
        self.assertEqual(buy.quantity, D(1))
        self.assertTrue(buy.reduce_only)

    def test_stale_market_or_little_collateral_blocks_new_short(self):
        self.assertIsNone(self.order(market=replace(self.market, observed_at=self.now - 76)).order)
        self.assertIsNone(self.order(account=replace(self.account, available=D("1100"))).order)
        buffer = replace(self.account, available=D("1175"))
        self.assertEqual(self.order(account=buffer).detail, "Insufficient free margin for the proposed short")

    def test_large_basis_and_other_orders_block_execution(self):
        self.assertIsNone(self.order(lp=replace(self.lp, equity_price=D(54))).order)
        self.assertIsNone(self.order(account=replace(self.account, open_orders=1)).order)

    def test_liquidity_limits_order_and_results_round_to_lot(self):
        market = replace(self.market, bids=((D(50), D("0.5919")),))
        self.assertEqual(self.order(market=market).order.quantity, D(".591"))

    def test_order_cap_uses_upper_price_band_for_sell_and_limit_for_buy(self):
        risk = replace(self.risk, max_order_usd=D(10))
        sell = choose_order(self.lp, self.market, self.account, D(1), risk, self.now).order
        self.assertEqual(sell.quantity, D(".153"))
        self.assertLessEqual(sell.quantity * self.market.max_price, risk.max_order_usd)
        smaller_lot = replace(self.market, min_qty=D(".16"))
        self.assertIsNone(choose_order(self.lp, smaller_lot, self.account, D(1), risk, self.now).order)

        account = replace(self.account, quantity=D(-52))
        buy = choose_order(self.lp, self.market, account, D(1), risk, self.now).order
        self.assertEqual(buy.quantity, D(".199"))
        self.assertLessEqual(buy.quantity * buy.price, risk.max_order_usd)

    def test_same_stock_pools_are_aggregated_and_individually_checked(self):
        extra = replace(self.lp, shares=D(1))
        order = choose_order(self.lp, self.market, self.account, D(1), self.risk, self.now, (extra,))
        self.assertEqual(order.order.quantity, D(4))
        mismatched = replace(extra, equity_price=D(54))
        result = choose_order(self.lp, self.market, self.account, D(1), self.risk, self.now, (mismatched,))
        self.assertIsNone(result.order)

    def test_constant_sparkline(self):
        self.assertEqual(len(sparkline([D(1)] * 4)), 4)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        risk = state(int(time.time()))[3]
        self.config = SimpleNamespace(
            risk=risk, assets=[SimpleNamespace(symbol="CRCL-USD", shares_per_unit=D(1), risk=risk)],
            max_portfolio_short_usd=D(4000), mode="live",
            paused_path=self.directory / "paused", net_capital_usd=None,
        )
        self.store = Store(self.directory, "test")
        self.addCleanup(self.store.db.close)
        self.metric, self.qfex = Mock(), Mock()
        lp, market, account, _ = state(int(time.time()))
        self.metric.read.return_value, self.qfex.market.return_value = lp, market
        self.account = account
        self.set_portfolio({"CRCL-USD": account})
        self.qfex.history.return_value = None

    def set_portfolio(self, positions, available=D(3000)):
        self.qfex.account.return_value = AccountPortfolio(positions, available, D(4000), D(0))

    def worker(self):
        return Worker(self.config, self.store, {"CRCL-USD": (self.metric,)}, self.qfex)

    def test_shadow_never_calls_submit_and_decides_once(self):
        self.config.mode = "shadow"
        self.worker().run_sample()
        self.worker().run_sample()
        self.qfex.submit.assert_not_called()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM cycles").fetchone()[0], 1)
        self.assertIn("Shadow", self.store.read_dashboard()["cycle"]["detail"])

    def test_stale_sample_does_not_consume_hourly_slot(self):
        self.config.mode = "shadow"
        now = int(time.time())
        lp = self.metric.read.return_value
        self.metric.read.return_value = replace(lp, quote_time=now - self.config.risk.max_data_age_seconds - 1)
        self.worker().run_sample()
        self.assertFalse(self.store.read_dashboard()["cycles"])
        self.metric.read.return_value = lp
        self.worker().run_sample()
        self.assertIn("Shadow", self.store.read_dashboard()["cycle"]["detail"])
        self.qfex.submit.assert_not_called()

    def test_changed_position_blocks_send_after_websocket_auth(self):
        before = self.qfex.account.return_value
        changed = replace(before, positions={"CRCL-USD": replace(self.account, quantity=D(-47))})
        self.qfex.account.side_effect = [before, changed]

        def check_before_send(order, client_id, preflight, *, symbol):
            self.assertFalse(preflight())
            return None

        self.qfex.submit.side_effect = check_before_send
        self.worker().run_sample()
        saved = self.store.read_dashboard()["order"]
        self.assertEqual(saved["state"], "resolved")
        self.assertIn("LOCAL_PRECHECK", saved["result"])

    def test_unchanged_alert_retries_failed_delivery(self):
        worker = self.worker()
        worker.alert_hook = "https://example.test/alerts"
        with patch("hedger.worker.send_signal", side_effect=[HedgeError("Unavailable"), None]) as send:
            worker.alert("Margin below floor")
            worker.alert("Margin below floor")
            worker.alert("Margin below floor")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(self.store.read_dashboard()["events"]), 1)

    def test_network_failure_does_not_submit_twice_after_restart(self):
        self.qfex.submit.side_effect = TimeoutError()
        self.worker().run_sample()
        pending, = self.store.unresolved()
        self.worker().run_sample()
        self.assertEqual(self.qfex.submit.call_count, 1)
        self.qfex.history.return_value = {
            "status": "FILLED", "filled": D(2), "quantity": D(3), "side": "SELL",
        }
        self.set_portfolio({"CRCL-USD": replace(self.account, quantity=D(-50))})
        self.worker().run_sample()
        self.assertEqual(self.store.unresolved(), [])
        self.assertEqual(self.qfex.submit.call_count, 1)
        self.assertIn("2 of 3", self.store.read_dashboard()["events"][0]["detail"])
        self.assertEqual(pending["state"], "pending")

    def test_pause_survives_worker_restart(self):
        self.config.paused_path.touch()
        self.worker().run_sample()
        self.worker().run_sample()
        self.qfex.submit.assert_not_called()
        self.assertIn("Paused", self.store.read_dashboard()["cycle"]["detail"])

    def test_writer_lock_is_exclusive(self):
        with writer_lock(self.directory):
            with self.assertRaisesRegex(Exception, "Another worker"):
                with writer_lock(self.directory):
                    pass


class MultiAssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory, "multi-test")
        self.addCleanup(self.store.db.close)
        now = int(time.time())
        lp, market, account, risk = state(now)
        self.symbols = ("CRCL-USD", "TSLA-USD")
        self.config = SimpleNamespace(
            risk=risk, assets=[SimpleNamespace(symbol=symbol, shares_per_unit=D(1), risk=risk)
                               for symbol in self.symbols],
            max_portfolio_short_usd=D(9000), mode="live", net_capital_usd=D(14000),
            paused_path=self.directory / "paused",
        )
        self.pools = {s: (Mock(read=Mock(return_value=replace(lp, pair=s[:4] + "B/USDT"))),)
                      for s in self.symbols}
        self.book = market
        self.positions = dict.fromkeys(self.symbols, account)
        self.available = D(3000)
        self.api = Mock()
        self.api.market.side_effect = lambda symbol, ref: replace(self.book, symbol=symbol)
        self.api.account.side_effect = self.account
        self.api.history.return_value = None
        self.api.submit.side_effect = self.fill

    def account(self, symbols):
        self.assertEqual(symbols, self.symbols)
        return AccountPortfolio(self.positions.copy(), self.available, D(4000), D(0))

    def fill(self, order, client, preflight, *, symbol):
        old = self.positions[symbol]
        change = order.quantity if order.side == "BUY" else -order.quantity
        self.positions[symbol] = replace(old, quantity=old.quantity + change)
        return {"status": "FILLED", "side": order.side, "quantity": order.quantity, "filled": order.quantity}

    def run_sample(self):
        Worker(self.config, self.store, self.pools, self.api).run_sample()

    def test_two_tickers_use_one_equity_balance(self):
        self.run_sample()
        self.run_sample()
        self.assertEqual([call.kwargs["symbol"] for call in self.api.submit.call_args_list], list(self.symbols))
        data = self.store.read_dashboard()["samples"][-1][1]
        self.assertEqual(D(data["combined_equity"]), D(14700))
        self.assertEqual(list(data["assets"]), list(self.symbols))
        self.assertEqual(self.store.unresolved(), [])

    def test_shared_margin_is_reserved_even_if_cash_snapshot_lags(self):
        self.available = D(1200)
        self.run_sample()
        self.assertEqual(self.api.submit.call_count, 1)
        self.assertIn("Insufficient free margin", self.store.read_dashboard()["cycles"][1]["detail"])

    def test_portfolio_notional_cap_stops_second_short(self):
        self.config.max_portfolio_short_usd = D(5000)
        self.run_sample()
        self.assertEqual(self.api.submit.call_count, 1)
        self.assertIn("shared short cap", self.store.read_dashboard()["cycles"][1]["detail"])

    def test_buyback_runs_first_and_unresolved_order_blocks_other_asset(self):
        self.positions["TSLA-USD"] = replace(self.positions["TSLA-USD"], quantity=D(-53))
        self.api.submit.side_effect = TimeoutError()
        self.run_sample()
        self.run_sample()
        self.assertEqual(self.api.submit.call_count, 1)
        first = self.api.submit.call_args
        self.assertEqual(first.kwargs["symbol"], "TSLA-USD")
        self.assertTrue(first.args[0].reduce_only)
        self.assertEqual(self.store.unresolved()[0]["symbol"], "TSLA-USD")

    def test_other_asset_can_reduce_when_an_lp_reader_fails(self):
        self.pools["CRCL-USD"][0].read.side_effect = OSError()
        self.positions["TSLA-USD"] = replace(self.positions["TSLA-USD"], quantity=D(-53))
        self.run_sample()
        self.assertEqual(self.api.submit.call_args.kwargs["symbol"], "TSLA-USD")
        snapshot = self.store.read_dashboard()["samples"][-1][1]
        self.assertIsNone(snapshot["combined_equity"])
        self.assertIsNone(snapshot["assets"]["CRCL-USD"]["lp_shares"])

    def test_shadow_reserves_shared_margin_without_sending_orders(self):
        self.available = D(1200)
        self.config.mode = "shadow"
        self.run_sample()
        self.api.submit.assert_not_called()
        crcl, tsla = self.store.read_dashboard()["cycles"]
        self.assertIn("Shadow", crcl["detail"])
        self.assertIn("Insufficient free margin", tsla["detail"])


class MigrationTests(unittest.TestCase):
    def test_legacy_pending_intent_and_decision_survive_upgrade(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            with sqlite3.connect(path / "hedger.sqlite3") as db:
                db.executescript("""
                    CREATE TABLE metadata (name TEXT PRIMARY KEY,value TEXT NOT NULL);
                    CREATE TABLE cycles (hour INTEGER PRIMARY KEY,observed_at INTEGER,detail TEXT);
                    CREATE TABLE intents (client_id TEXT PRIMARY KEY,hour INTEGER REFERENCES cycles(hour),
                        side TEXT,quantity TEXT,price TEXT,position_before TEXT,created_at INTEGER,state TEXT,result TEXT);
                    INSERT INTO metadata VALUES ('identity','old-config');
                    INSERT INTO cycles VALUES (6000,1,'SELL CRCL');
                    INSERT INTO intents VALUES ('abc',6000,'SELL','2','50','-40',1,'pending',NULL);
                """)
            with Store(path, "shared-account", legacy_identities={"old-config": "CRCL-USD"}) as store:
                self.assertTrue(store.cycle_exists(6000, "CRCL-USD"))
                self.assertFalse(store.cycle_exists(6000, "TSLA-USD"))
                order, = store.unresolved()
                self.assertEqual(order["client_id"], "abc")
                self.assertEqual(order["symbol"], "CRCL-USD")
                self.assertEqual(store.reserved(6000), D(100))
                self.assertEqual(store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with Store(path, "shared-account") as store:
                self.assertEqual(len(store.unresolved()), 1)


class ConfigTests(unittest.TestCase):
    def test_multi_config_and_legacy_share_account_identity(self):
        root = Path(__file__).resolve().parents[1]
        old = load(root / "config.example.toml")
        new = load(root / "config.multi.example.toml")
        self.assertEqual(old.identity, new.identity)
        self.assertEqual(old.legacy_identities, new.legacy_identities)

        path = root / "config.multi.example.toml"
        source = path.read_text()
        entry = source[source.index("[[assets]]"):].split("# To add another ticker")[0]
        new_asset = entry.replace("CRCL-USD", "TSLA-USD")
        with TemporaryDirectory() as folder:
            config_file = Path(folder) / "multi.toml"
            config_file.write_text(source + "\n" + new_asset)
            with self.assertRaisesRegex(ValueError, "configured more than once"):
                load(config_file)
            configured_salt, = new.assets[0].pools[0]["salts"]
            new_asset = new_asset.replace(f'salts = ["{configured_salt}"]', 'salts = ["21"]')
            config_file.write_text(source + "\n" + new_asset)
            loaded = load(config_file)
            self.assertEqual({asset.symbol for asset in loaded.assets}, {"CRCL-USD", "TSLA-USD"})
            config_file.write_text((source + "\n" + new_asset).replace('max_portfolio_short_usd = "6000"\n', ""))
            with self.assertRaisesRegex(ValueError, "max_portfolio_short_usd"):
                load(config_file)


class AdapterTests(unittest.TestCase):
    def test_qfex_uses_explicit_subaccount_and_signed_short(self):
        api = QFEX({"symbol": "CRCL-USD", "account_id": "account-test"}, private=False)
        with patch.object(api, "get", side_effect=[
            {"positions": [{
                "symbol": "CRCL-USD", "position": -50, "open_orders": 0, "margin_mode": "cross",
                "average_price": 50,
            }], "balance": {
                "available_balance": 2001, "unrealised_pnl": 10, "net_funding": 1, "order_margin": 0,
            }},
            {"accounts": [{"account_id": "account-test", "is_master": False, "equity": 4000,
                           "available_balance": 2000}]},
        ]):
            position = api.account()
        self.assertEqual(position.quantity, D(-50))
        self.assertEqual(position.available, D(2000))
        self.assertEqual(position.equity, D(4000))
        self.assertTrue(position.supported)

    def test_shared_account_accepts_managed_shorts_only(self):
        api = QFEX({"account_id": "account-test"}, private=False)
        rows = [{"symbol": symbol, "position": -10, "open_orders": 0, "margin_mode": "cross"}
                for symbol in ("CRCL-USD", "TSLA-USD")]
        response = {"positions": rows, "balance": {
            "available_balance": 2000, "net_funding": 1, "order_margin": 0,
        }}
        balances = {"accounts": [{"account_id": "account-test", "is_master": False, "equity": 4000,
                                  "available_balance": 2000}]}
        with patch.object(api, "get", side_effect=[response, balances, response, balances]):
            both = api.account(("CRCL-USD", "TSLA-USD"))
            one = api.account(("CRCL-USD",))
        self.assertTrue(all(row.supported for row in both.positions.values()))
        self.assertEqual(both.equity, D(4000))
        self.assertFalse(one.positions["CRCL-USD"].supported)

    def test_primary_account_is_allowed_for_read_only_shadow(self):
        config = {"symbol": "CRCL-USD", "account_id": "account-test"}
        balances = {"accounts": [{"account_id": "account-test", "is_master": True, "equity": 500,
                                  "available_balance": 400}]}
        positions = {"positions": [], "balance": {"available_balance": 400, "order_margin": 0,
                                                  "net_funding": 0}}
        probe = QFEX(config, private=False, read_only=True)
        with patch.object(probe, "get", side_effect=[positions, balances]):
            portfolio = probe.account(("CRCL-USD",))
        self.assertEqual(portfolio.equity, D(500))
        self.assertEqual(portfolio.positions["CRCL-USD"].quantity, D(0))
        with patch("hedger.qfex.connect") as connect:
            with self.assertRaisesRegex(HedgeError, "read-only"):
                probe.submit(Order("SELL", D(1), D(50)), "test")
            connect.assert_not_called()
        live = QFEX(config, private=False)
        with patch.object(live, "get", side_effect=[positions, balances]):
            with self.assertRaisesRegex(HedgeError, "primary account"):
                live.account(("CRCL-USD",))

    def test_account_uuid_mismatch_has_distinct_diagnostic(self):
        api = QFEX({"account_id": "account-test"}, private=False, read_only=True)
        positions = {"positions": [], "balance": {"order_margin": 0}}
        balances = {"accounts": [{"account_id": "different", "is_master": False}]}
        with patch.object(api, "get", side_effect=[positions, balances]):
            with self.assertRaisesRegex(HedgeError, "configured account UUID"):
                api.account(("CRCL-USD",))

    def test_uat_pins_rest_and_trading_to_sandbox(self):
        api = QFEX({"account_id": "account-test", "symbol": "CRCL-USD", "environment": "uat"}, private=False)
        with patch("hedger.qfex.get_json", return_value={"data": []}) as request:
            api.reference()
            self.assertTrue(request.call_args.args[1].startswith("https://api.qfex.io/"))
        with patch("hedger.qfex.connect") as connect:
            ws = connect.return_value.__enter__.return_value
            ws.recv.return_value = '{"authenticated":true}'
            api.submit(Order("SELL", D(".1"), D("50")), "test", lambda: False)
            self.assertEqual(connect.call_args.args[0], "wss://trade.qfex.io/")

    def test_read_only_trade_connection_sends_auth_only(self):
        api = QFEX({"account_id": "account-test"}, private=False, read_only=True)
        with patch("hedger.qfex.connect") as connect:
            ws = connect.return_value.__enter__.return_value
            ws.recv.return_value = '{"authenticated":true}'
            api.verify_trade_connection()
        self.assertEqual(connect.call_args.args[0], "wss://trade.qfex.com/")
        ws.send.assert_called_once()
        self.assertIn('"type": "auth"', ws.send.call_args.args[0])
        self.assertIn('"account_id": "account-test"', ws.send.call_args.args[0])

    def test_account_discovery_omits_requested_account_override(self):
        for account_id in (None, "account-test"):
            api = QFEX({"account_id": account_id}, private=False, read_only=True)
            api.secret_key = "dummy"
            with patch("hedger.qfex.get_json", return_value={"accounts": []}) as request:
                api.account_balances()
                sent_headers = request.call_args.args[2]
            self.assertEqual(sent_headers.get("x-qfex-requested-account-id"), account_id)

    def test_pause_can_interrupt_before_order_send(self):
        api = QFEX({"symbol": "CRCL-USD", "account_id": "account-test"}, private=False)
        with patch("hedger.qfex.connect") as connect:
            ws = connect.return_value.__enter__.return_value
            ws.recv.return_value = '{"authenticated":true}'
            result = api.submit(Order("BUY", D(".045"), D("50.070")), "test", lambda: False)
        self.assertIsNone(result)
        self.assertEqual(ws.send.call_count, 1)

    def test_submission_window_expiring_during_preflight_skips_order(self):
        api = QFEX({"symbol": "CRCL-USD", "account_id": "account-test"}, private=False)
        with patch.object(api, "authenticated_trade_connection") as connection, \
                patch("hedger.qfex.time.monotonic", side_effect=[0, 20]):
            ws = connection.return_value.__enter__.return_value
            result = api.submit(Order("BUY", D(".1"), D(50)), "test")
        self.assertIsNone(result)
        ws.send.assert_not_called()

    def test_exact_ioc_json_and_partial_fill(self):
        api = QFEX({"symbol": "CRCL-USD", "account_id": "account-test"}, private=False)
        with patch("hedger.qfex.connect") as connect:
            ws = connect.return_value.__enter__.return_value
            ws.recv.side_effect = [
                '{"authenticated":true}',
                '{"order_response":{"status":"ACK","client_order_id":"test","symbol":"CRCL-USD"}}',
                '{"order_response":{"status":"FILLED","client_order_id":"test","symbol":"CRCL-USD","quantity_remaining":0.001}}',
            ]
            result = api.submit(Order("BUY", D(".045"), D("50.070")), "test")
        self.assertEqual(result["filled"], D(".044"))
        sent = ws.send.call_args_list[-1].args[0]
        self.assertIn('"price":50.070', sent)
        self.assertIn('"reduce_only":true', sent)


if __name__ == "__main__":
    unittest.main()
