"""Dashboard: alert list, alert detail, market view.

A thin, read-only FastAPI + HTMX app over the DuckDB file. It makes no
external calls and writes nothing. Run it with `pmad serve`.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from pmad.rules import DEFAULT_RULES, load_rules
from pmad.ui import queries as Q
from pmad.ui.pages import HERE, alert_context, market_context, setup_env

PAGE = 50


def create_app(db_path: str | Path, rules_path: str | Path | None = None) -> FastAPI:
    con = duckdb.connect(str(db_path), read_only=True)
    risk_cfg = load_rules(rules_path or DEFAULT_RULES).market_risk

    app = FastAPI(title="Polymarket Anomaly Detector", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    setup_env(tpl.env, static=False)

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
        ctx = alert_context(cur(), alert_id)
        if ctx is None:
            raise HTTPException(404, "no such alert")
        return tpl.TemplateResponse(request, "alert.html", ctx)

    @app.get("/markets/{condition_id}", response_class=HTMLResponse)
    def market_view(request: Request, condition_id: str):
        ctx = market_context(cur(), condition_id, risk_cfg)
        if ctx is None:
            raise HTTPException(404, "market not stored")
        return tpl.TemplateResponse(request, "market.html", ctx)

    return app
