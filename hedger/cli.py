"""Operator interface for the Linux worker and position dashboard."""
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import json
import logging
import os
import sys
import time

from rich.console import Console
from rich.live import Live

from .config import credential, load
from .dashboard import render
from .demo import DEMO_IDENTITY, seed
from .metric import Metric, discover
from .model import HedgeError
from .pilot import run_pilot
from .qfex import QFEX
from .store import Store
from .worker import portfolio_snapshot, read_inputs, run


def dashboard(console, directory, identity, mode, paused, stale_after, once, legacy_identities=None):
    def frame():
        with Store(directory, identity, read_only=True, legacy_identities=legacy_identities) as store:
            data = store.read_dashboard()
        panel = render(data, mode, paused.exists(), console.width, stale_after)
        if not once and console.is_terminal and len(console.render_lines(panel)) > console.height:
            return render(data, mode, paused.exists(), console.width, stale_after, compact=True)
        return panel
    if once or not console.is_terminal:
        console.print(frame())
        return
    with Live(frame(), console=console, auto_refresh=False, screen=True) as live:
        try:
            while True:
                time.sleep(2)
                live.update(frame(), refresh=True)
        except KeyboardInterrupt:
            return


def public(config, console, as_json=False):
    readers = {asset.symbol: tuple(Metric(pool) for pool in asset.pools) for asset in config.assets}
    groups, books, errors, _ = read_inputs(config, readers, QFEX(config.qfex, private=False), private=False)
    now = int(time.time())
    data = portfolio_snapshot(config, groups, books, errors, None, now)
    if config.legacy_format:
        symbol = config.assets[0].symbol
        if symbol in errors:
            raise HedgeError(errors[symbol])
        lp = groups[symbol][0]
        data = {
            "metric": asdict(lp), "qfex_mid": books[symbol].mid,
            "fresh": data["assets"][symbol]["fresh"],
        } if as_json else {
            "pair": lp.pair, "symbol": symbol, "block": lp.block, "bins": lp.bins,
            "equity_tokens": lp.equity_tokens, "stable_tokens": lp.stable_tokens, "lp_value": lp.value,
            "lp_shares": lp.shares, "qfex_mid": books[symbol].mid, "position": None,
            "fresh": data["assets"][symbol]["fresh"],
        }
    if as_json:
        print(json.dumps(data, default=str, indent=2))
    else:
        console.print(render({"samples": [(now, data)], "events": [], "cycle": None, "order": None},
                             "public", width=console.width))


def hook(name):
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    file = Path(directory) / name if directory else None
    if file and file.is_file():
        url = credential(name)
        if not url.startswith("https://"):
            raise ValueError(f"{name} must be an HTTPS URL")
        return url
    return None


def main():
    parser = argparse.ArgumentParser(prog="metric-hedger")
    parser.add_argument("--config", default="/etc/metric-hedger/config.toml")
    cmds = parser.add_subparsers(dest="command", required=True)
    cmds.add_parser("run", help="Run hourly hedge decisions and frequent monitoring").add_argument("--once", action="store_true")
    cmds.add_parser("pilot", help="Run or resume the capped CRCL production round trip").add_argument(
        "--state-dir", type=Path, required=True, help="Separate private directory for pilot receipts")
    cmds.add_parser("dashboard", help="Watch your local position ledger").add_argument("--once", action="store_true")
    cmds.add_parser("demo", help="Open the dashboard using simulated positions")
    cmds.add_parser("public", help="Inspect live Metric inventory and public QFEX price").add_argument("--json", action="store_true")
    cmds.add_parser("discover", help="Find active Metric positions for a public owner").add_argument("owner")
    cmds.add_parser("pause", help="Persistently pause new hedge orders")
    cmds.add_parser("resume", help="Remove the operator pause")
    args = parser.parse_args()
    console = Console(highlight=False, markup=False)
    try:
        if args.command == "demo":
            with TemporaryDirectory(prefix="metric-hedger-demo-") as temp:
                state = Path(temp)
                seed(state)
                dashboard(console, state, DEMO_IDENTITY, "demo", state / "paused", 99999, False)
            return 0
        if args.command == "discover":
            print(json.dumps(discover(args.owner), indent=2))
            return 0
        config = load(args.config)
        if args.command == "run":
            logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
            run(config, args.once, hook("heartbeat-url"), hook("alert-url"))
        elif args.command == "pilot":
            logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
            return run_pilot(config, args.state_dir)
        elif args.command == "dashboard":
            dashboard(console, config.state_dir, config.identity, config.mode, config.paused_path,
                      config.sample_seconds * 2 + 30, args.once, config.legacy_identities)
        elif args.command == "public":
            public(config, console, args.json)
        else:
            if args.command == "pause":
                config.state_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
                config.paused_path.touch()
                print("New orders paused.")
            else:
                config.paused_path.unlink(missing_ok=True)
                print("Operator pause cleared. The hourly schedule and order reconciliation still apply.")
        return 0
    except (HedgeError, OSError, ValueError, KeyError) as error:
        detail = str(error) if isinstance(error, HedgeError) else f"{type(error).__name__} in setup or response"
        print(f"metric-hedger: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
