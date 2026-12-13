"""Run rules over stored data and record the run."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

import duckdb

from oddly import db
from oddly.models import Alert
from oddly.rules import LoadedRules, RunWindow
from oddly.scoring.market_risk import assess_markets


@dataclass
class RunResult:
    run_id: str
    config_hash: str
    window: RunWindow
    alerts: list[Alert]
    per_rule: dict[str, int] = field(default_factory=dict)


def run_rules(con: duckdb.DuckDBPyConnection, loaded: LoadedRules, window: RunWindow) -> RunResult:
    started = datetime.now(UTC).replace(tzinfo=None)
    params = {
        "start": window.start.isoformat() if window.start else None,
        "end": window.end.isoformat() if window.end else None,
        "condition_ids": list(window.condition_ids) if window.condition_ids else None,
        "rules": [r.rule_id for r in loaded.rules],
    }
    run_id = hashlib.sha1(f"{started.isoformat()}|{loaded.config_hash}|{json.dumps(params)}".encode()).hexdigest()[:16]

    alerts: list[Alert] = []
    per_rule: dict[str, int] = {}
    for rule in loaded.rules:
        found = rule.run(con, window)
        for a in found:
            a.evidence["run_id"] = run_id
            a.evidence["config_hash"] = loaded.config_hash
        per_rule[rule.rule_id] = len(found)
        alerts.extend(found)

    # Final score = anomaly score x market outcome-risk score.
    if loaded.market_risk is not None and alerts:
        risk = assess_markets(con, loaded.market_risk, [a.market_id for a in alerts])
        for a in alerts:
            r = risk[a.market_id]
            a.evidence["anomaly_score"] = a.score
            a.evidence["market_risk"] = r
            a.score = round(a.score * r["score"], 4)

    db.insert_alerts(con, alerts)
    n_trades = con.execute("SELECT count(*) FROM trades").fetchone()[0]
    con.execute(
        "INSERT INTO rule_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
        [run_id, started, loaded.config_hash, loaded.yaml_text, json.dumps(params), n_trades, len(alerts)],
    )
    return RunResult(run_id, loaded.config_hash, window, alerts, per_rule)
