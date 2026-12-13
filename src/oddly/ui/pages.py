"""Page contexts and template setup shared by the live app and the static export."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
from jinja2 import Environment, FileSystemLoader, select_autoescape

from oddly.backtest.report import DISCLAIMER
from oddly.ui import queries as Q
from oddly.ui.chart import Marker, VLine, price_chart
from oddly.ui.urls import install as install_urls

HERE = Path(__file__).parent
Mask = Callable[[str], str]


def short(addr: str | None) -> str:
    return f"{addr[:8]}…{addr[-6:]}" if addr and len(addr) > 16 else (addr or "")


def usd(v: Any) -> str:
    return "" if v is None else f"{float(v):,.0f}"


def pct(v: Any) -> str:
    return "" if v is None else f"{float(v):.1%}"


def dt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return v
    return v.strftime("%Y-%m-%d %H:%M:%S")


def pretty(v: Any) -> str:
    return json.dumps(v, indent=2, default=str, ensure_ascii=False)


def compact(v: Any) -> str:
    """12,345 -> 12.3k, 1,234,567 -> 1.2M."""
    if v is None:
        return ""
    v = float(v)
    for div, suffix in ((1e6, "M"), (1e3, "k")):
        if abs(v) >= div:
            return f"{v / div:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{v:,.0f}"


def hours(v: Any) -> str:
    """Hours as a short duration: 45 min, 3.4 h, 2.1 days."""
    if v is None:
        return ""
    v = float(v)
    if v < 1:
        return f"{max(1, round(v * 60))} min"
    return f"{v:.1f} h" if v < 48 else f"{v / 24:.1f} days"


def setup_env(env: Environment, *, static: bool, exported_markets: set[str] | None = None) -> Environment:
    env.filters.update(short=short, usd=usd, pct=pct, dt=dt, pretty=pretty, compact=compact, hours=hours)
    env.globals["DISCLAIMER"] = DISCLAIMER
    install_urls(env, static=static, exported_markets=exported_markets)
    return env


def static_env(exported_markets: set[str]) -> Environment:
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape(["html"]))
    return setup_env(env, static=True, exported_markets=exported_markets)


def _token0_price(t: dict[str, Any], token0: str | None) -> float:
    return t["price"] if (t["token_id"] == token0 or t.get("outcome_index") == 0) else 1 - t["price"]


def alert_context(con: duckdb.DuckDBPyConnection, alert_id: str, label: Mask = short) -> dict[str, Any] | None:
    """Everything alert.html needs. `label` renders a wallet in chart tooltips."""
    a = Q.get_alert(con, alert_id)
    if a is None:
        return None
    ev = a["evidence"]
    market = Q.get_market(con, a["market_id"])
    trades = Q.trades(con, a["trade_ids"])
    here = [t for t in trades if t["condition_id"] == a["market_id"]]
    chart = None
    if market:
        token0 = market["token_ids"][0] if market["token_ids"] else None
        measured = ev.get("measured", {})
        vlines = []
        if measured.get("deciding_time"):
            vlines.append(VLine(datetime.fromisoformat(str(measured["deciding_time"])), "deciding time", "deciding_time"))
        window = Q.chart_window([t["timestamp"] for t in here] + [v.time for v in vlines])
        # Formal resolution can come days later: mark it only if it falls in the window.
        resolved = measured.get("resolved_at") or market.get("resolved_at")
        if resolved and window:
            r = datetime.fromisoformat(str(resolved))
            if window[0] <= r <= window[1]:
                vlines.append(VLine(r, "resolved", "resolved_at"))
        series = Q.price_series(con, market, *(window or (None, None)))
        outcome0 = market["outcomes"][0] if market["outcomes"] else "outcome 1"
        markers = [
            Marker(t["timestamp"], _token0_price(t, token0),
                   f"{t['side']} {t['usdc']:,.0f} USDC of {t['outcome']} @ {t['price']:.3f} "
                   f"({label(t['wallet'])}, {dt(t['timestamp'])})")
            for t in here
        ]  # fmt: skip
        chart = price_chart(
            series, markers=markers, vlines=vlines, title=f"Price of '{outcome0}' (dots: trades in this alert)"
        )
    return {"a": a, "ev": ev, "market": market, "trades": trades, "chart": chart}


def market_context(con: duckdb.DuckDBPyConnection, condition_id: str, risk_cfg) -> dict[str, Any] | None:
    market = Q.get_market(con, condition_id.lower())
    if market is None:
        return None
    rows, total = Q.list_alerts(con, Q.AlertFilter(market_id=market["condition_id"], limit=200))
    vlines = [VLine(market["resolved_at"], "resolved", "resolved_at")] if market["resolved_at"] else []
    outcome0 = market["outcomes"][0] if market["outcomes"] else "outcome 1"
    return {
        "m": market,
        "risk": Q.market_risk(con, risk_cfg, market["condition_id"]),
        "stats": Q.market_stats(con, market["condition_id"]),
        "complete": Q.market_complete(con, market["condition_id"]),
        "buyers": Q.top_buyers(con, market["condition_id"]),
        "rows": rows, "total": total,
        "chart": price_chart(Q.price_series(con, market), vlines=vlines, title=f"Price of '{outcome0}'"),
    }  # fmt: skip
