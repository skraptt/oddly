"""Dashboard: alert list, alert detail, market view.

A thin, read-only FastAPI + HTMX app over the DuckDB file. It makes no
external calls and writes nothing. Run it with `pmad serve`.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from pmad.backtest.report import DISCLAIMER
from pmad.rules import DEFAULT_RULES, load_rules
from pmad.ui import queries as Q
from pmad.ui.chart import Marker, VLine, price_chart

HERE = Path(__file__).parent
PAGE = 50


def _short(addr: str | None) -> str:
    return f"{addr[:8]}…{addr[-6:]}" if addr and len(addr) > 16 else (addr or "")


def _usd(v: Any) -> str:
    return "" if v is None else f"{float(v):,.0f}"


def _pct(v: Any) -> str:
    return "" if v is None else f"{float(v):.1%}"


def _dt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return v
    return v.strftime("%Y-%m-%d %H:%M:%S")


def _pretty(v: Any) -> str:
    return json.dumps(v, indent=2, default=str, ensure_ascii=False)


def _token0_price(t: dict[str, Any], token0: str | None) -> float:
    return t["price"] if (t["token_id"] == token0 or t.get("outcome_index") == 0) else 1 - t["price"]


def create_app(db_path: str | Path, rules_path: str | Path | None = None) -> FastAPI:
    con = duckdb.connect(str(db_path), read_only=True)
    risk_cfg = load_rules(rules_path or DEFAULT_RULES).market_risk

    app = FastAPI(title="Polymarket Anomaly Detector", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(short=_short, usd=_usd, pct=_pct, dt=_dt, pretty=_pretty)
    tpl.env.globals["DISCLAIMER"] = DISCLAIMER

    def cur() -> duckdb.DuckDBPyConnection:
        return con.cursor()

    def _filter(run_id, rule_id, min_score, q, wallet, page) -> Q.AlertFilter:
        return Q.AlertFilter(
            run_id=run_id or None, rule_id=rule_id or None, min_score=min_score, q=q.strip(),
            wallet=wallet.strip(), limit=PAGE, offset=max(page, 0) * PAGE,
        )  # fmt: skip

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    @app.get("/alerts", response_class=HTMLResponse)
    def alerts(
        request: Request,
        run_id: str = "",
        rule_id: str = "",
        min_score: float = Query(0.0, ge=0, le=1),
        q: str = "",
        wallet: str = "",
        page: int = Query(0, ge=0),
    ):
        c = cur()
        all_runs = Q.runs(c)
        if not run_id and "run_id" not in request.query_params and all_runs:
            run_id = all_runs[0]["run_id"]  # latest run by default
        f = _filter(run_id, rule_id, min_score, q, wallet, page)
        rows, total = Q.list_alerts(c, f)
        ctx = {
            "rows": rows, "total": total, "f": f, "page": page, "pages": (total + PAGE - 1) // PAGE,
            "runs": all_runs, "rule_ids": Q.rule_ids(c),
        }  # fmt: skip
        name = "_rows.html" if request.headers.get("HX-Request") else "index.html"
        return tpl.TemplateResponse(request, name, ctx)

    @app.get("/alerts/{alert_id}", response_class=HTMLResponse)
    def alert_detail(request: Request, alert_id: str):
        c = cur()
        a = Q.get_alert(c, alert_id)
        if a is None:
            raise HTTPException(404, "no such alert")
        ev = a["evidence"]
        market = Q.get_market(c, a["market_id"])
        trades = Q.trades(c, a["trade_ids"])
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
            series = Q.price_series(c, market, *(window or (None, None)))
            outcome0 = market["outcomes"][0] if market["outcomes"] else "outcome 1"
            markers = [
                Marker(t["timestamp"], _token0_price(t, token0),
                       f"{t['side']} {t['usdc']:,.0f} USDC of {t['outcome']} @ {t['price']:.3f} "
                       f"({_short(t['wallet'])}, {_dt(t['timestamp'])})")
                for t in here
            ]  # fmt: skip
            chart = price_chart(
                series, markers=markers, vlines=vlines,
                title=f"Price of '{outcome0}' (dots: trades in this alert)",
            )  # fmt: skip
        ctx = {"a": a, "ev": ev, "market": market, "trades": trades, "chart": chart}
        return tpl.TemplateResponse(request, "alert.html", ctx)

    @app.get("/markets/{condition_id}", response_class=HTMLResponse)
    def market_view(request: Request, condition_id: str):
        c = cur()
        market = Q.get_market(c, condition_id.lower())
        if market is None:
            raise HTTPException(404, "market not stored")
        rows, total = Q.list_alerts(c, Q.AlertFilter(market_id=market["condition_id"], limit=200))
        vlines = [VLine(market["resolved_at"], "resolved", "resolved_at")] if market["resolved_at"] else []
        outcome0 = market["outcomes"][0] if market["outcomes"] else "outcome 1"
        ctx = {
            "m": market,
            "risk": Q.market_risk(c, risk_cfg, market["condition_id"]),
            "stats": Q.market_stats(c, market["condition_id"]),
            "complete": Q.market_complete(c, market["condition_id"]),
            "buyers": Q.top_buyers(c, market["condition_id"]),
            "rows": rows, "total": total,
            "chart": price_chart(Q.price_series(c, market), vlines=vlines, title=f"Price of '{outcome0}'"),
        }  # fmt: skip
        return tpl.TemplateResponse(request, "market.html", ctx)

    return app
