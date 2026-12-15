"""Live mode: a daily review queue of recently resolved markets.

Rule 2 needs a known winner, so "live" means *just resolved*, not open
markets. Each run:

1. lists closed markets whose end date falls in the last `days` days and
   whose volume reaches the frame's floor (a fresh listing every time, since
   it changes; the response is still cached);
2. keeps those in the backtest frame (`config/frame.yaml`: resolved, binary,
   enough volume, no sports games or recurring price/weather series) that no
   earlier run has scanned;
3. screens them for surprises (the winner traded below rule 2's entry price
   in the window before its deciding time), the only markets where rule 2 can
   fire, using one price-history request per market;
4. loads the surprises' metadata and trades;
5. runs the rules over the whole live database, so its latest run holds every
   live alert (`oddly export-site` takes alerts from the latest run).

Scanned markets are recorded in `ingest_coverage` (scope 'live_scan', with
whether each was a surprise), so a market is screened once. A market that
closed but is not resolved yet is skipped and tried again on the next run
while it is still inside the window.

Coverage is deliberately the same as the backtest's, so what the backtest
measured applies to the queue, including its limits (docs/methodology.md).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import duckdb

from oddly import db
from oddly.backtest.frame import FrameConfig, classify
from oddly.backtest.runner import RunResult, run_rules
from oddly.backtest.surprises import scan_markets
from oddly.ingest.data_api import DataApiClient
from oddly.ingest.gamma import GammaClient
from oddly.ingest.pipeline import ingest_market_trades, ingest_markets
from oddly.rules import LoadedRules, RunWindow

SCOPE = "live_scan"


@dataclass
class LiveResult:
    listed: int = 0
    in_frame: int = 0
    already_scanned: int = 0
    scanned: int = 0
    surprises: list[str] = field(default_factory=list)
    run: RunResult | None = None
    skipped: dict[str, int] = field(default_factory=dict)


def scanned_markets(con: duckdb.DuckDBPyConnection) -> set[str]:
    return {r[0] for r in con.execute("SELECT key FROM ingest_coverage WHERE scope = ?", [SCOPE]).fetchall()}


def run_live(
    con: duckdb.DuckDBPyConnection,
    gamma: GammaClient,
    data_api: DataApiClient,
    loaded: LoadedRules,
    frame_cfg: FrameConfig,
    *,
    now: datetime,
    days: int = 7,
    max_scan: int | None = None,
) -> LiveResult:
    r2 = next((r for r in loaded.rules if r.rule_id == "pre_resolution_concentration"), None)
    if r2 is None:
        raise ValueError("live mode screens for rule 2's surprises; enable pre_resolution_concentration")
    c = r2.config
    end_from, end_to = (now - timedelta(days=days)).date().isoformat(), now.date().isoformat()
    out = LiveResult()
    done = scanned_markets(con)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    listing = gamma.iter_markets(
        closed=True, end_date_min=end_from, end_date_max=end_to,
        volume_num_min=frame_cfg.min_volume_shares, refresh=True,
    )  # fmt: skip
    for row in listing:
        out.listed += 1
        outcome, cid = classify(row, end_from=end_from, end_to=end_to, cfg=frame_cfg)
        if cid is None:
            out.skipped[outcome] = out.skipped.get(outcome, 0) + 1
            continue
        if cid in seen:
            continue
        seen.add(cid)
        out.in_frame += 1
        if cid in done:
            out.already_scanned += 1
            continue
        candidates.append(row)

    surprises = []
    for row, surprise in scan_markets(
        candidates, data_api, max_price=c.max_entry_price, lookback_hours=c.window_hours,
        threshold=c.price_decided_threshold, max_scan=max_scan,
    ):  # fmt: skip
        out.scanned += 1
        cid = (row.get("conditionId") or "").lower()
        db.record_coverage(con, SCOPE, cid, "surprise" if surprise else "no surprise", now, now)
        if surprise:
            surprises.append(surprise.condition_id)
    out.surprises = surprises

    if surprises:
        ingest_markets(con, gamma, data_api, surprises)
        for cid in surprises:
            ingest_market_trades(con, data_api, cid)
    out.run = run_rules(con, loaded, RunWindow())
    return out


def live_numbers(con: duckdb.DuckDBPyConnection, run: RunResult, *, days: int, now: datetime) -> dict[str, str]:
    """Values for a live story template (see docs/demo/live.yaml)."""
    screened, surprises = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE source = 'surprise') FROM ingest_coverage WHERE scope = ?", [SCOPE]
    ).fetchone()
    return {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "days": str(days),
        "screened": f"{screened:,}",
        "surprises": f"{surprises:,}",
        "alerts": f"{len(run.alerts):,}",
        "markets_flagged": f"{len({a.market_id for a in run.alerts}):,}",
        "config_hash": run.config_hash,
    }


def fill_story(template: Any, values: dict[str, str]) -> Any:
    """Fill {placeholders} in every string of a story; unknown names are left as they are."""

    class Keep(dict):
        def __missing__(self, key: str) -> str:
            return "{" + key + "}"

    if isinstance(template, str):
        return template.format_map(Keep(values))
    if isinstance(template, list):
        return [fill_story(v, values) for v in template]
    if isinstance(template, dict):
        return {k: fill_story(v, values) for k, v in template.items()}
    return template

