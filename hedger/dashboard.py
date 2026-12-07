"""Terminal dashboard for live, shadow, demo, and public inspection."""
from datetime import datetime, timezone
import time

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .model import D, decimal

UP = "#5fe3bb"
DOWN = "#fea77b"
INK = "#dce9f7"
MUTED = "#9ab1c7"
BLUE = "#79baff"
AMBER = "#ffd183"
STEPS = "▁▂▃▄▅▆▇█"


def qty(value, places=3):
    return f"{decimal(value):,.{places}f}"


def usd(value):
    value = decimal(value)
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%H:%M:%S UTC")


def card(title, rows, color):
    table = Table.grid(expand=True, padding=(0, 1))
    table.add_column(style=MUTED, min_width=12)
    table.add_column(justify="right", style=INK)
    for key, value in rows:
        table.add_row(key, value)
    return Panel(table, title=Text(title, style=f"bold {color}"), title_align="left", border_style=color)


def positions(text, lp, short, width):
    if short is None:
        text.append("Account position available after QFEX authentication.\n", style=MUTED)
        return
    width = max(8, min(21, (width - 30) // 2))
    scale = max(abs(lp), abs(short), D("0.001"))
    for label, value, color in (("Metric LP", lp, UP), ("QFEX perp", short, DOWN)):
        step = round(abs(value) / scale * width)
        left = " " * (width - step) + "█" * step if value < 0 else " " * width
        right = "█" * step + " " * (width - step) if value >= 0 else " " * width
        text.append(f"{label:<11}", style=MUTED)
        text.append(left, style=color)
        text.append("│", style=MUTED)
        text.append(right, style=color)
        text.append(f" {value:+.3f}\n", style=color)


def sparkline(values):
    lo, hi = min(values), max(values)
    if hi == lo:
        return STEPS[3] * len(values)
    return "".join(STEPS[round((v - lo) / (hi - lo) * 7)] for v in values)


def render(data, mode, paused=False, width=96, stale_after=150, compact=False):
    samples = data["samples"]
    if samples and "assets" in samples[-1][1]:
        return render_portfolio(data, mode, paused, width, stale_after, compact)
    title = Text("METRIC  /  QFEX", style=f"bold {INK}")
    title.append(f"    {mode.upper()}", style=f"bold {AMBER if mode == 'live' else BLUE}")
    if paused:
        title.append("    PAUSED", style=f"bold {AMBER}")
    if not samples:
        detail = "Waiting for the first position snapshot."
        if data["events"]:
            detail = data["events"][0]["detail"]
        return Panel(Text(detail), title=title, title_align="left", border_style=BLUE)
    stamp, row = samples[-1]
    public = row.get("position") is None
    ts = Text("  " + utc(stamp), style=MUTED)
    if not row.get("fresh", False) or (mode != "demo" and time.time() - stamp > stale_after):
        ts.append("  STALE", style=f"bold {AMBER}")

    token, stable = row["pair"].split("/", maxsplit=1)
    lp = card(f"Metric · {row['pair']}", [
        (token, qty(row["equity_tokens"])), (stable, qty(row["stable_tokens"], 2)),
        ("LP value est.", usd(row["lp_value"])), ("Block / bins", f"{row['block']:,} / {row['bins']}"),
    ], UP)
    qf_rows = [("Perp midpoint", usd(row["qfex_mid"]))]
    if public:
        qf_rows.insert(0, ("Position", "Unavailable"))
    else:
        qf_rows = [
            ("Perp quantity", qty(row["position"])), *qf_rows,
            ("Subaccount equity", usd(row["qfex_equity"])), ("Free margin", usd(row["free_margin"])),
        ]
    qfex = card(f"QFEX · {row['symbol']}", qf_rows, DOWN)

    if width >= 76:
        row_layout = Table.grid(expand=True)
        row_layout.add_column(ratio=1)
        row_layout.add_column(ratio=1)
        row_layout.add_row(lp, qfex)
    else:
        row_layout = Group(lp, qfex)

    exposure = Text()
    positions(exposure, decimal(row["lp_shares"]), None if public else decimal(row["qfex_shares"]), width)
    if public:
        exposure.append(f"Metric long    +{qty(row['lp_shares'])} share equivalents\n", style=UP)
    else:
        exposure.append("Values in share equivalents\n", style=MUTED)
    if not public:
        exposure.append(f"Net exposure   {decimal(row['net_shares']):+.3f} shares   {usd(row['net_usd'])}\n", style=AMBER)
        exposure.append(f"Combined equity est.   {usd(row['combined_equity'])}", style=INK)
        if "capital_pnl" in row:
            exposure.append(f"  ·  Net P&L est.   {usd(row['capital_pnl'])}", style=INK)
        tail = samples[-max(8, min(28, width - 57)):]
        trend = [decimal(observation["net_usd"]) for _, observation in tail]
        if len(trend) > 1:
            exposure.append(f"\nResidual USD   {sparkline(trend)}", style=BLUE)
            exposure.append(f"   {usd(min(trend))} to {usd(max(trend))}", style=MUTED)
    exposure_panel = Panel(exposure, title="Equity exposure", title_align="left", border_style=BLUE)

    latest = Text()
    cycle = data["cycle"]
    if cycle:
        latest.append(f"Last decision  {utc(cycle['observed_at'])}  {cycle['detail']}\n", style=INK)
    order = data["order"]
    if order:
        latest.append(f"Last order     {order['side']} {order['quantity']}  ·  {order['state']}\n", style=INK)
    for event in data["events"][:2]:
        latest.append(f"{utc(event['created_at'])}  {event['detail']}\n",
                      style=AMBER if event["level"] == "warning" else MUTED)
    group = Group(ts, row_layout, exposure_panel, latest) if latest else Group(ts, row_layout, exposure_panel)
    return Panel(group, title=title, title_align="left", border_style=BLUE, box=box.ROUNDED)


def render_portfolio(data, mode, paused, width, stale_after, compact):
    stamp, summary = data["samples"][-1]
    title = Text("METRIC  /  QFEX", style=f"bold {INK}")
    title.append(f"    {mode.upper()}", style=f"bold {AMBER if mode == 'live' else BLUE}")
    if paused:
        title.append("    PAUSED", style=f"bold {AMBER}")
    stamp_text = Text(" " + utc(stamp), style=MUTED)
    if mode != "demo" and time.time() - stamp > stale_after:
        stamp_text.append("  STALE SNAPSHOT", style=f"bold {AMBER}")
    elif not summary["fresh"]:
        stamp_text.append("  PARTIAL SNAPSHOT", style=f"bold {AMBER}")

    def amount(value, formatter):
        return "—" if value is None else formatter(value)

    totals = [
        ("Metric LP value est.", amount(summary["lp_value"], usd)),
        ("QFEX equity", amount(summary["qfex_equity"], usd)),
        ("QFEX free margin", amount(summary["free_margin"], usd)),
        ("Combined equity est.", amount(summary["combined_equity"], usd)),
        ("Gross residual exposure", amount(summary["gross_residual_usd"], usd)),
    ]
    if summary["capital_pnl"] is not None:
        totals.append(("Net P&L est.", usd(summary["capital_pnl"])))
    summary_panel = card("Portfolio · shared subaccount", totals, BLUE)
    cycles = {row.get("symbol"): row for row in data.get("cycles", [])}
    if compact:
        matrix = Table(expand=True, box=box.SIMPLE, pad_edge=False)
        matrix.add_column("Ticker", style=INK)
        matrix.add_column("LP shares", justify="right", style=UP)
        matrix.add_column("Perp shares", justify="right", style=DOWN)
        matrix.add_column("Net USD", justify="right", style=AMBER)
        matrix.add_column("Status", justify="right", style=MUTED)
        for symbol, row in summary["assets"].items():
            matrix.add_row(symbol, amount(row["lp_shares"], qty), amount(row["qfex_shares"], qty),
                           amount(row["net_usd"], usd), "Fresh" if row["fresh"] else "Check data")
        return Panel(Group(stamp_text, summary_panel, matrix, Text("dashboard --once for pool details", style=MUTED)),
                     title=title, title_align="left", border_style=BLUE)
    cards = []
    card_width = width // 2 if width >= 106 and len(summary["assets"]) > 1 else width
    for symbol, row in summary["assets"].items():
        current = Text()
        for pool in row["pools"]:
            equity, stable = pool["pair"].split("/", maxsplit=1)
            current.append(f"{pool['pair']}   {qty(pool['equity_tokens'])} {equity}"
                           f"   {qty(pool['stable_tokens'], 2)} {stable}\n", style=UP)
        if not row["fresh"]:
            current.append(f"{row['error'] or 'Data stale'}\n", style=AMBER)
        if row["lp_shares"] is not None:
            positions(current, decimal(row["lp_shares"]),
                      None if row["qfex_shares"] is None else decimal(row["qfex_shares"]), card_width)
        elif row["qfex_shares"] is not None:
            current.append(f"QFEX perp   {decimal(row['qfex_shares']):+.3f} share equivalents\n", style=DOWN)
        if row["net_shares"] is not None:
            usd_exposure = amount(row["net_usd"], usd)
            current.append(f"Net exposure   {decimal(row['net_shares']):+.3f} shares   {usd_exposure}\n", style=AMBER)
        if row["qfex_mid"] is not None:
            current.append(f"QFEX midpoint   {usd(row['qfex_mid'])}\n", style=MUTED)
        recent = [sample["assets"][symbol]["net_usd"] for _, sample in data["samples"][-28:]
                  if symbol in sample.get("assets", {}) and sample["assets"][symbol]["net_usd"] is not None
                  and sample["assets"][symbol]["fresh"]]
        if len(recent) > 1:
            current.append(f"Residual USD   {sparkline([decimal(value) for value in recent])}\n", style=BLUE)
        if cycle := cycles.get(symbol):
            current.append(f"{utc(cycle['observed_at'])}  {cycle['detail']}", style=INK)
        cards.append(Panel(current, title=Text(symbol, style=f"bold {INK}"), title_align="left", border_style=BLUE))
    last = Text()
    if order := data["order"]:
        last.append(f"Last order   {order.get('symbol', '')} {order['side']} {order['quantity']} · {order['state']}\n", style=INK)
    for event in data["events"][:2]:
        last.append(f"{utc(event['created_at'])}  {event['detail']}\n",
                    style=AMBER if event["level"] == "warning" else MUTED)
    if card_width < width:
        columns = Table.grid(expand=True, padding=(0, 1))
        columns.add_column(ratio=1)
        columns.add_column(ratio=1)
        for index in range(0, len(cards), 2):
            columns.add_row(cards[index], cards[index + 1] if index + 1 < len(cards) else "")
        cards = [columns]
    return Panel(Group(stamp_text, summary_panel, *cards, last), title=title, title_align="left", border_style=BLUE)
