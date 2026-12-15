"""Known cases: do the rules flag markets where suspicious trading was publicly reported?

The stratified backtest measures calibration (do flagged positions win more
often than priced?), which needs no labels but cannot say whether the rules
catch what a reviewer would want caught. This module checks a short, public
list of reported cases (`config/known_cases.yaml`), market by market:

- did any rule raise an alert in the market, on the reported outcome?
- how does the best alert's score compare with the alerts of reference
  databases (the backtest's surprise and control samples)? A case alert at the
  95th percentile would reach a reviewer; one at the 30th would be buried;
- if nothing fired, why not: rule 2's view of the reported outcome's buying in
  the window before the deciding time, by entry price, so a miss can be traced
  to a threshold.

Everything is aggregated per market. The output never lists wallets: the case
file names no person or account, and this module does not try to match a
report to a wallet. A reported case is not a finding of wrongdoing, and an
alert in one is not either.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import yaml
from pydantic import BaseModel

from oddly.rules import LoadedRules
from oddly.rules.pre_resolution import PreResolutionConcentration

PRICE_BUCKETS = [(0.0, 0.05), (0.05, 0.20), (0.20, 0.50), (0.50, 1.0)]


class CaseMarket(BaseModel):
    condition_id: str
    outcome: str


class Case(BaseModel):
    id: str
    summary: str
    reported: date
    markets: list[CaseMarket]
    sources: list[str]


class CaseFile(BaseModel):
    version: str
    cases: list[Case]


def load_cases(path: Path | str) -> CaseFile:
    return CaseFile.model_validate(yaml.safe_load(Path(path).read_text()))


def latest_run(con: duckdb.DuckDBPyConnection) -> str | None:
    row = con.execute("SELECT run_id FROM rule_runs ORDER BY started_at DESC LIMIT 1").fetchone()
    return row[0] if row else None


def run_alerts(con: duckdb.DuckDBPyConnection, run_id: str) -> list[dict[str, Any]]:
    rows = con.execute(
        """SELECT rule_id, market_id, score, evidence FROM alerts
           WHERE json_extract_string(evidence, '$.run_id') = ?""",
        [run_id],
    ).fetchall()
    return [{"rule_id": r, "market_id": m, "score": s, "evidence": json.loads(e)} for r, m, s, e in rows]


def percentile(value: float, population: list[float]) -> float | None:
    """Share of the population scoring strictly below value, plus half the ties (0-100)."""
    if not population:
        return None
    below = sum(1 for p in population if p < value)
    ties = sum(1 for p in population if p == value)
    return round(100 * (below + ties / 2) / len(population), 1)


def _bought_outcome(alert: dict[str, Any]) -> str | None:
    if alert["rule_id"] == "pre_resolution_concentration":
        return alert["evidence"].get("market", {}).get("winning_outcome")
    trades = alert["evidence"].get("trades") or []
    outcomes = {t.get("outcome") for t in trades if t.get("side") == "BUY"}
    return outcomes.pop() if len(outcomes) == 1 else None


def rule2_view(con: duckdb.DuckDBPyConnection, loaded: LoadedRules, cid: str, outcome: str) -> dict[str, Any]:
    """Buying of `outcome` in rule 2's window before the deciding time, by entry price."""
    rule = next((r for r in loaded.rules if isinstance(r, PreResolutionConcentration)), None)
    if rule is None:
        return {"note": "rule 2 is not enabled"}
    c = rule.config
    table = rule.build_deciding_times(con)
    row = con.execute(f"SELECT deciding_time, deciding_time_source FROM {table} WHERE condition_id = ?", [cid]).fetchone()
    if not row or row[0] is None:
        return {"note": "no deciding time (market incomplete or unresolved)"}
    decided, source = row
    # Every buy of the outcome in the window, as rule 2 reads them.
    per_wallet = con.execute(
        """
        SELECT wallet, price, size * price AS usdc
        FROM trades
        WHERE condition_id = ? AND side = 'BUY' AND outcome = ?
          AND timestamp < ? AND timestamp >= ? - to_hours(CAST(? AS INTEGER))
        """,
        [cid, outcome, decided, decided, c.window_hours],
    ).fetchall()
    buckets = []
    for lo, hi in PRICE_BUCKETS:
        sel = [(w, u) for w, p, u in per_wallet if lo <= p < hi or (hi == 1.0 and p == 1.0)]
        by_wallet: dict[str, float] = {}
        for w, u in sel:
            by_wallet[w] = by_wallet.get(w, 0.0) + u
        buckets.append(
            {
                "price": f"{lo:.2f}-{hi:.2f}",
                "usdc": round(sum(u for _, u in sel), 2),
                "wallets": len(by_wallet),
                "largest_wallet_usdc": round(max(by_wallet.values()), 2) if by_wallet else 0.0,
            }
        )
    # The outcome's price just before the deciding time, from trades of either side.
    px = con.execute(
        """
        WITH t AS (
          SELECT timestamp, CASE WHEN outcome = ? THEN price ELSE 1 - price END AS p, size * price AS usdc
          FROM trades WHERE condition_id = ? AND timestamp < ? AND size * price >= ?
        )
        SELECT (SELECT p FROM t WHERE timestamp <= ? - INTERVAL 1 HOUR ORDER BY timestamp DESC LIMIT 1),
               (SELECT p FROM t WHERE timestamp <= ? - INTERVAL 6 HOUR ORDER BY timestamp DESC LIMIT 1),
               (SELECT p FROM t WHERE timestamp <= ? - to_hours(CAST(? AS INTEGER)) ORDER BY timestamp DESC LIMIT 1)
        """,
        [outcome, cid, decided, c.price_min_trade_usdc, decided, decided, decided, c.window_hours],
    ).fetchone()
    return {
        "deciding_time": decided.isoformat(),
        "deciding_time_source": source,
        "window_hours": c.window_hours,
        "max_entry_price": c.max_entry_price,
        "min_position_usdc": c.min_position_usdc,
        "price_before": {"1h": px[0], "6h": px[1], f"{c.window_hours}h": px[2]},
        "buys_by_price": buckets,
    }


def evaluate(
    con: duckdb.DuckDBPyConnection,
    loaded: LoadedRules,
    cases: CaseFile,
    run_id: str,
    references: list[tuple[str, duckdb.DuckDBPyConnection]],
) -> dict[str, Any]:
    alerts = run_alerts(con, run_id)
    # Reference scores per rule: a case alert is ranked only against the same rule,
    # since a rule that could not fire in the reference (e.g. rule 1 without wallet
    # histories) has no population to be compared with.
    ref_scores: dict[str, list[float]] = {}
    ref_runs = []
    for name, rcon in references:
        rid = latest_run(rcon)
        if rid:
            ref = run_alerts(rcon, rid)
            for a in ref:
                ref_scores.setdefault(a["rule_id"], []).append(a["score"])
            ref_runs.append({"name": name, "run_id": rid, "alerts": len(ref)})
    out_cases = []
    for case in cases.cases:
        markets = []
        for cm in case.markets:
            m = con.execute(
                "SELECT question, winning_outcome FROM markets WHERE condition_id = ?", [cm.condition_id]
            ).fetchone()
            n_trades = con.execute("SELECT count(*) FROM trades WHERE condition_id = ?", [cm.condition_id]).fetchone()[0]
            here = [a for a in alerts if a["market_id"] == cm.condition_id]
            on_outcome = [a for a in here if _bought_outcome(a) == cm.outcome]
            best = max(on_outcome, key=lambda a: a["score"], default=None)
            per_rule: dict[str, int] = {}
            best_by_rule: dict[str, dict[str, Any]] = {}
            for a in on_outcome:
                per_rule[a["rule_id"]] = per_rule.get(a["rule_id"], 0) + 1
                pop = ref_scores.get(a["rule_id"], [])
                b = best_by_rule.get(a["rule_id"])
                if b is None or a["score"] > b["score"]:
                    best_by_rule[a["rule_id"]] = {
                        "score": round(a["score"], 4), "percentile": percentile(a["score"], pop),
                        "reference_alerts": len(pop),
                    }  # fmt: skip
            markets.append(
                {
                    "condition_id": cm.condition_id,
                    "question": m[0] if m else None,
                    "outcome": cm.outcome,
                    "winning_outcome": m[1] if m else None,
                    "trades_loaded": n_trades,
                    "alerts_in_market": len(here),
                    "alerts_on_outcome": per_rule,
                    "best_score": round(best["score"], 4) if best else None,
                    "best_rule": best["rule_id"] if best else None,
                    "best_by_rule": best_by_rule,
                    "rule2": rule2_view(con, loaded, cm.condition_id, cm.outcome) if m else None,
                }
            )
        out_cases.append({"id": case.id, "summary": case.summary, "reported": str(case.reported),
                          "sources": case.sources, "markets": markets})  # fmt: skip
    flagged = sum(1 for c in out_cases if any(m["best_score"] is not None for m in c["markets"]))
    return {
        "run_id": run_id,
        "config_hash": loaded.config_hash,
        "case_file_version": cases.version,
        "references": ref_runs,
        "reference_alerts": sum(len(v) for v in ref_scores.values()),
        "reference_alerts_by_rule": {k: len(v) for k, v in sorted(ref_scores.items())},
        "cases": out_cases,
        "cases_flagged": flagged,
    }


def _usd(x: float | None) -> str:
    return "–" if x is None else f"{x:,.0f}"


def _px(x: float | None) -> str:
    return "–" if x is None else f"{x:.2f}"


def render_markdown(report: dict[str, Any], disclaimer: str) -> str:
    n = len(report["cases"])
    lines = [
        "# Known cases",
        "",
        f"Rules config `{report['config_hash']}`, run `{report['run_id']}`, case file v{report['case_file_version']}.",
        f"Reference alerts: {report['reference_alerts']} "
        + "(" + ", ".join(f"{r['name']}: {r['alerts']}, run `{r['run_id']}`" for r in report["references"]) + ").",
        "",
        f"**{report['cases_flagged']} of {n} cases** had at least one alert on the reported outcome.",
        "",
        "Each case alert is ranked only against reference alerts of the same rule "
        "(percentile: share of them scoring lower; – where the rule raised none in the reference).",
        "",
        "| Case | Market | Rule | Alerts on outcome | Best score | Percentile vs same rule |",
        "|---|---|---|---:|---:|---:|",
    ]
    for c in report["cases"]:
        for m in c["markets"]:
            q = f"{m['question']} ({m['outcome']})"
            if not m["alerts_on_outcome"]:
                lines.append(f"| {c['id']} | {q} | none | 0 | – | – |")
            for rule, n_alerts in m["alerts_on_outcome"].items():
                b = m["best_by_rule"][rule]
                pct = "–" if b["percentile"] is None else f"{b['percentile']:.0f}"
                lines.append(f"| {c['id']} | {q} | {rule} | {n_alerts} | {b['score']:.2f} | {pct} |")
    lines += ["", "## Per case", ""]
    for c in report["cases"]:
        lines += [f"### {c['id']}", "", c["summary"], "", "Sources: " + ", ".join(c["sources"]), ""]
        for m in c["markets"]:
            lines.append(f"**{m['question']}** (`{m['condition_id']}`), reported outcome {m['outcome']}, "
                         f"won: {m['winning_outcome']}; {m['trades_loaded']:,} trades loaded.")  # fmt: skip
            r2 = m.get("rule2") or {}
            if "deciding_time" not in r2:
                lines += ["", f"Rule 2: {r2.get('note', 'n/a')}", ""]
                continue
            pb = r2["price_before"]
            lines += [
                "",
                f"Rule 2 deciding time {r2['deciding_time']} ({r2['deciding_time_source']}). "
                f"Price of {m['outcome']} before it: {r2['window_hours']}h {_px(pb.get(str(r2['window_hours']) + 'h'))}, "
                f"6h {_px(pb['6h'])}, 1h {_px(pb['1h'])}. Rule 2 counts buys below {r2['max_entry_price']:.2f} "
                f"of at least {r2['min_position_usdc']:,.0f} USDC per wallet.",
                "",
                f"| Buys of {m['outcome']} in the {r2['window_hours']}h window, by price | USDC | Wallets | Largest wallet, USDC |",
                "|---|---:|---:|---:|",
            ]
            for b in r2["buys_by_price"]:
                lines.append(f"| {b['price']} | {_usd(b['usdc'])} | {b['wallets']} | {_usd(b['largest_wallet_usdc'])} |")
            lines.append("")
    lines += ["---", "", f"*{disclaimer} A reported case is not a finding of wrongdoing either.*", ""]
    return "\n".join(lines)


def write_cases_report(out: Path, report: dict[str, Any], disclaimer: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    (out / "cases.json").write_text(json.dumps(report, indent=2, default=str))
    path = out / "cases.md"
    path.write_text(render_markdown(report, disclaimer))
    return path
