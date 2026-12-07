"""Validated operator configuration. Connection secrets are loaded as files."""
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import hashlib
import os
import re
import tomllib
from urllib.parse import urlsplit
from uuid import UUID

from .model import Risk, positive


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ValueError("Expected an EVM address")
    return value.lower()


def credential(name, filename=None):
    if filename:
        return Path(filename).read_text().strip()
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory and (Path(directory) / name).is_file():
        return (Path(directory) / name).read_text().strip()
    raise ValueError(f"Missing {name} credential file")


@dataclass(frozen=True)
class Asset:
    symbol: str
    shares_per_unit: Decimal
    pools: tuple[dict, ...]
    risk: Risk


@dataclass(frozen=True)
class Config:
    mode: str
    state_dir: Path
    sample_seconds: int
    risk: Risk
    net_capital_usd: Decimal | None
    assets: tuple[Asset, ...]
    qfex: dict
    identity: str
    legacy_identities: dict[str, str]
    max_portfolio_short_usd: Decimal
    legacy_format: bool

    @property
    def paused_path(self):
        return self.state_dir / "paused"


def parse_metric(raw, mode):
    metric = dict(raw)
    for field in ("pool", "owner", "equity_token", "stable_token"):
        metric[field] = address(metric[field])
    if metric["equity_token"] == metric["stable_token"]:
        raise ValueError("Pool tokens must differ")
    metric["chain_id"] = int(metric["chain_id"])
    if metric["chain_id"] not in (1, 56, 4663):
        raise ValueError("Supported Metric chains are Ethereum, BNB and Robinhood")
    metric["salts"] = tuple(sorted(set(int(s) for s in metric["salts"])))
    if not metric["salts"] or any(not 0 <= s < 2**80 for s in metric["salts"]):
        raise ValueError("Supply all managed position salts as uint80 strings")
    if not 1 <= int(metric.get("confirmations", 3)) <= 100:
        raise ValueError("confirmations must be between 1 and 100")
    metric["shares_per_token"] = positive(metric["shares_per_token"])
    metric["multiplier"] = metric.get("multiplier", "fixed")
    if metric["multiplier"] not in ("fixed", "bstocks-ui"):
        raise ValueError("Unsupported Metric token multiplier")
    metric["stable_usd_assumption"] = positive(metric.get("stable_usd_assumption", "1"))
    if mode == "live" and metric.get("mapping_verified") is not True:
        raise ValueError("Verify each issuer share conversion and contract mapping before live mode")
    return metric


def parse_risk(stated):
    params = {key: positive(stated[key]) for key in Risk.__annotations__ if key != "max_data_age_seconds"}
    risk = Risk(**params, max_data_age_seconds=int(stated["max_data_age_seconds"]))
    if not 10 <= risk.max_data_age_seconds <= 600:
        raise ValueError("max_data_age_seconds must be between 10 and 600")
    if not 0 < risk.reserve_fraction <= 1 or risk.max_slippage_bps >= 10000:
        raise ValueError("Reserve fraction or slippage limit is out of range")
    if risk.alert_exposure_usd < risk.tolerance_usd:
        raise ValueError("Alert threshold must be at least the exposure tolerance")
    return risk


def legacy_identity(metric, symbol, account_id, shares_per_unit):
    return hashlib.sha256(repr((
        metric["chain_id"], metric["pool"], metric["owner"], metric["salts"],
        metric["equity_token"], metric["stable_token"], metric["shares_per_token"], metric["multiplier"],
        symbol, account_id, shares_per_unit,
    )).encode()).hexdigest()


def load(path):
    with open(path, "rb") as stream:
        raw = tomllib.load(stream)
    runtime = raw["runtime"]
    mode = runtime.get("mode", "shadow")
    if mode not in ("shadow", "live"):
        raise ValueError("runtime.mode must be shadow or live")
    if mode == "live" and runtime.get("enable_live_orders") is not True:
        raise ValueError("Live mode requires enable_live_orders = true")
    rate = int(runtime.get("sample_seconds", 60))
    if not 10 <= rate <= 300:
        raise ValueError("sample_seconds must be between 10 and 300")

    qfex = dict(raw["qfex"])
    account_id = UUID(qfex["account_id"])
    if mode == "live" and not account_id.int:
        raise ValueError("A real QFEX subaccount ID is required in live mode")
    qfex["account_id"] = str(account_id)
    environment = qfex.get("environment", "prod")
    if environment not in ("prod", "uat"):
        raise ValueError("qfex.environment must be prod or uat")

    stated = raw["risk"]
    risk = parse_risk(stated)
    legacy_format = "assets" not in raw
    if legacy_format:
        entries = [{"symbol": qfex["symbol"], "shares_per_unit": qfex["shares_per_unit"],
                    "metric": [raw["metric"]]}]
    else:
        if "metric" in raw or "symbol" in qfex or "shares_per_unit" in qfex:
            raise ValueError("Move top-level Metric settings and ticker mapping into assets")
        entries = raw["assets"]
    if not entries:
        raise ValueError("Configure at least one asset")

    assets, known_symbols, seen_positions, legacy_ids = [], set(), set(), {}
    for row in entries:
        symbol = row["symbol"]
        if not re.fullmatch(r"[A-Z0-9.]+-USD", symbol) or symbol in known_symbols:
            raise ValueError("Each asset needs a distinct USD equity ticker")
        known_symbols.add(symbol)
        unit = positive(row["shares_per_unit"])
        pools = tuple(parse_metric(metric, mode) for metric in row["metric"])
        if not pools:
            raise ValueError(f"{symbol} needs at least one Metric LP")
        for metric in pools:
            for salt in metric["salts"]:
                entry = metric["chain_id"], metric["pool"], metric["owner"], salt
                if entry in seen_positions:
                    raise ValueError("A Metric position was configured more than once")
                seen_positions.add(entry)
            if environment == "prod":
                legacy_ids[legacy_identity(metric, symbol, qfex["account_id"], unit)] = symbol
        overrides = row.get("risk", {})
        allowed = set(Risk.__annotations__) - {"min_free_margin_usd", "reserve_fraction"}
        if overrides.keys() - allowed:
            raise ValueError("Asset risk overrides must use per-asset risk fields")
        assets.append(Asset(symbol, unit, pools, parse_risk({**stated, **overrides})))

    if len(assets) > 1 and "max_portfolio_short_usd" not in stated:
        raise ValueError("Multi-asset config requires risk.max_portfolio_short_usd")
    cap = positive(stated.get("max_portfolio_short_usd", risk.max_short_usd))
    state_dir = Path(runtime["state_dir"]).expanduser()
    if not state_dir.is_absolute():
        raise ValueError("runtime.state_dir must be an absolute path")
    prefix = "qfex-subaccount" if environment == "prod" else "qfex-uat-subaccount"
    identity = hashlib.sha256(f"{prefix}:{account_id}".encode()).hexdigest()
    cost = runtime.get("net_capital_usd")
    return Config(mode, state_dir, rate, risk, positive(cost) if cost is not None else None,
                  tuple(assets), qfex, identity, legacy_ids, cap, legacy_format)


def rpc_url(metric):
    url = metric.get("rpc_url") or credential(metric.get("rpc_credential", "metric-rpc-url"), metric.get("rpc_url_file"))
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("The Metric RPC URL must use HTTPS")
    return url
