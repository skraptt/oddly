"""Backtest report: top flagged markets and wallets, and how each rule compares
with a baseline of ordinary positions.

There is no ground truth for "traded with prior knowledge", so the report does
not claim precision. What it can show is calibration: across resolved markets,
positions bought at price p should win about p of the time. If flagged positions
win far more often than their entry prices imply, while a baseline of similar
positions does not, the rule is picking out activity that requires review.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from oddly.backtest.runner import RunResult
from oddly.backtest.stats import by_market
from oddly.rules import LoadedRules
from oddly.rules.base import window_sql

DISCLAIMER = (
    "Flagged activity is a pattern that requires human review, not a finding of "
    "wrongdoing. Luck, fast reading of public news and hedging elsewhere produce the "
    "same patterns. Wallets are pseudonymous addresses; no attempt is made to identify "
    "who controls them."
)


@dataclass
class Calibration:
    """Win rate of positions vs the probability implied by their entry prices."""

    positions: int
    wins: int
    expected_wins: float
    usdc: float
    # {condition_id: (wins, expected wins)}, for the market-level bootstrap.
    by_market: dict[str, tuple[float, float]] = field(default_factory=dict)

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.positions if self.positions else None

    @property
    def implied_rate(self) -> float | None:
        return self.expected_wins / self.positions if self.positions else None

    @property
    def lift(self) -> float | None:
        return self.wins / self.expected_wins if self.expected_wins else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "positions": self.positions, "wins": self.wins,
            "expected_wins": round(self.expected_wins, 2), "usdc": round(self.usdc, 2),
            "win_rate": self.win_rate, "implied_win_rate": self.implied_rate, "lift": self.lift,
        }  # fmt: skip


def _calibration(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> Calibration:
    """`sql` yields one row per position: (condition_id, won BOOLEAN, avg_price DOUBLE, usdc DOUBLE)."""
    rows = con.execute(
        f"SELECT condition_id, count(*), count(*) FILTER (WHERE won), sum(avg_price), sum(usdc) "
        f"FROM ({sql}) GROUP BY condition_id",
        params,
    ).fetchall()
    return Calibration(
        sum(r[1] for r in rows), sum(r[2] for r in rows),
        sum(r[3] for r in rows), sum(r[4] for r in rows),
        {r[0]: (float(r[2]), float(r[3])) for r in rows},
    )  # fmt: skip


_POSITIONS = """
    SELECT t.wallet, t.condition_id, t.token_id,
           t.token_id = m.token_ids[m.winning_outcome_index + 1] AS won,
           sum(t.size * t.price) / sum(t.size) AS avg_price,
           sum(t.size * t.price) AS usdc,
           min(t.timestamp) AS first_buy
    FROM trades t JOIN markets m USING (condition_id) {join}
    WHERE t.side = 'BUY' AND m.winning_outcome_index IS NOT NULL {extra}
    GROUP BY 1, 2, 3, 4
"""


def calibration_for_rule(
    con, loaded: LoadedRules, rule_id: str, result: RunResult, with_markets: bool = False
) -> dict[str, Any]:
    """Flagged vs baseline calibration. `with_markets` adds the per-market wins and expected
    wins ("by_market") that the stratified report bootstraps."""
    rule = next((r for r in loaded.rules if r.rule_id == rule_id), None)
    if rule is None:
        return {}
    alerts = [a for a in result.alerts if a.rule_id == rule_id]
    c = rule.config

    if rule_id == "fresh_wallet_single_market":
        where, params = window_sql(result.window, "first_buy", "condition_id")
        baseline_sql = f"SELECT * FROM ({_POSITIONS.format(extra='', join='')}) WHERE usdc >= ? {where}"
        baseline = _calibration(con, baseline_sql, [c.min_position_usdc, *params])
        keys = [(a.wallets[0], a.market_id, a.evidence["measured"]["token_id"]) for a in alerts]
        flagged_sql = (
            f"SELECT p.* FROM ({_POSITIONS.format(extra='', join='')}) p "
            "JOIN (SELECT unnest(?::STRUCT(w VARCHAR, c VARCHAR, t VARCHAR)[], recursive := true)) k "
            "ON p.wallet = k.w AND p.condition_id = k.c AND p.token_id = k.t"
        )
        flagged = (
            _calibration(con, flagged_sql, [[{"w": w, "c": m, "t": t} for w, m, t in keys]])
            if keys else Calibration(0, 0, 0.0, 0.0)
        )
        baseline_label = f"all resolved-market positions >= {c.min_position_usdc:,.0f} USDC"
    elif rule_id == "coordinated_wallets":  # the group's positions in its shared markets vs all positions
        where, params = window_sql(result.window, "first_buy", "condition_id")
        baseline_sql = f"SELECT * FROM ({_POSITIONS.format(extra='', join='')}) WHERE usdc >= ? {where}"
        baseline = _calibration(con, baseline_sql, [c.min_trade_usdc, *params])
        keys = sorted({
            (w, e["condition_id"], e["token_id"])
            for a in alerts for e in a.evidence["entries"] for w in (e["wallet_a"], e["wallet_b"])
        })  # fmt: skip
        if result.window.condition_ids:  # a group's shared entries can lie outside the window; the baseline does not
            ids = {m.lower() for m in result.window.condition_ids}
            keys = [k for k in keys if k[1].lower() in ids]
        flagged_sql = (
            f"SELECT p.* FROM ({_POSITIONS.format(extra='', join='')}) p "
            "JOIN (SELECT unnest(?::STRUCT(w VARCHAR, c VARCHAR, t VARCHAR)[], recursive := true)) k "
            "ON p.wallet = k.w AND p.condition_id = k.c AND p.token_id = k.t"
        )
        flagged = (
            _calibration(con, flagged_sql, [[{"w": w, "c": m, "t": t} for w, m, t in keys]])
            if keys else Calibration(0, 0, 0.0, 0.0)
        )  # fmt: skip
        baseline_label = f"all resolved-market positions >= {c.min_trade_usdc:,.0f} USDC"
    elif rule_id == "improbable_accuracy":  # all long-shot positions vs those of flagged wallets
        ps = [p for p in rule.positions(con) if p["history_complete"] or not c.require_complete_history]
        if result.window.condition_ids:
            ids = {m.lower() for m in result.window.condition_ids}
            ps = [p for p in ps if p["condition_id"] in ids]
        flagged_wallets = {a.wallets[0] for a in alerts}

        def calib(rows: list[dict]) -> Calibration:
            return Calibration(
                len(rows), sum(1 for p in rows if p["won"]),
                sum(p["avg_price"] for p in rows), sum(p["usdc"] for p in rows), by_market(rows),
            )  # fmt: skip

        baseline = calib(ps)
        flagged = calib([p for p in ps if p["wallet"] in flagged_wallets])
        baseline_label = (
            f"all held long-shot positions (average entry < {c.max_entry_price}, >= "
            f"{c.min_position_usdc:,.0f} USDC"
            + (", wallets with complete history only)" if c.require_complete_history else ")")
        )
    else:  # pre_resolution_concentration: same deciding times, window and price filter, either outcome
        table = rule.build_deciding_times(con)
        where, params = window_sql(result.window, "d.deciding_time", "m.condition_id")
        extra = (
            f"AND d.deciding_time IS NOT NULL AND t.price < ? AND t.timestamp < d.deciding_time "
            f"AND t.timestamp >= d.deciding_time - to_seconds(CAST(? * 3600 AS BIGINT)) {where}"
        )
        baseline_sql = (
            f"SELECT * FROM ({_POSITIONS.format(extra=extra, join=f'JOIN {table} d USING (condition_id)')}) "
            "WHERE usdc >= ?"
        )
        baseline = _calibration(
            con, baseline_sql, [c.max_entry_price, c.window_hours, *params, c.min_position_usdc]
        )
        n = len(alerts)
        flagged = Calibration(
            n, n,
            sum(a.evidence["measured"]["avg_entry_price"] for a in alerts),
            sum(a.evidence["measured"]["position_usdc"] for a in alerts),
            by_market(
                {"condition_id": a.market_id, "won": True, "avg_price": a.evidence["measured"]["avg_entry_price"]}
                for a in alerts
            ),
        )  # fmt: skip
        baseline_label = (
            f"all buys < {c.max_entry_price} within {c.window_hours:g}h before the same deciding "
            f"time ({c.deciding_time_method}), >= {c.min_position_usdc:,.0f} USDC, either outcome"
        )
    out = {"flagged": flagged.as_dict(), "baseline": baseline.as_dict(), "baseline_label": baseline_label}
    if with_markets:
        out["by_market"] = {"flagged": flagged.by_market, "baseline": baseline.by_market}
    return out


def _flagged_usdc(a) -> float:
    """USDC behind an alert: the position (rules 1, 2), the group's shared
    entries (rule 4) or the winning long shots (rule 3)."""
    m = a.evidence.get("measured", {})
    for key in ("position_usdc", "group_usdc", "won_usdc"):
        if m.get(key) is not None:
            return float(m[key])
    return 0.0


def top_markets(con, result: RunResult, limit: int = 20) -> list[dict[str, Any]]:
    questions = dict(con.execute(
        "SELECT condition_id, question FROM markets WHERE condition_id IN (SELECT unnest(?))",
        [sorted({a.market_id for a in result.alerts})],
    ).fetchall())  # fmt: skip
    by_market: dict[str, dict[str, Any]] = {}
    for a in result.alerts:
        e = by_market.setdefault(a.market_id, {
            "condition_id": a.market_id, "question": questions.get(a.market_id),
            "alerts": 0, "wallets": set(), "rules": set(), "score_sum": 0.0, "max_score": 0.0,
            "flagged_usdc": 0.0,
        })  # fmt: skip
        e["alerts"] += 1
        e["wallets"].update(a.wallets)
        e["rules"].add(a.rule_id)
        e["score_sum"] += a.score
        e["max_score"] = max(e["max_score"], a.score)
        e["flagged_usdc"] += _flagged_usdc(a)
    rows = sorted(by_market.values(), key=lambda e: (-e["score_sum"], e["condition_id"]))[:limit]
    for e in rows:
        e["wallets"], e["rules"] = len(e["wallets"]), sorted(e["rules"])
        e["score_sum"] = round(e["score_sum"], 3)
    return rows


def top_wallets(result: RunResult, limit: int = 20) -> list[dict[str, Any]]:
    by_wallet: dict[str, dict[str, Any]] = {}
    for a in result.alerts:
        for w in a.wallets:
            e = by_wallet.setdefault(w, {
                "wallet": w, "alerts": 0, "markets": set(), "rules": set(), "score_sum": 0.0,
                "flagged_usdc": 0.0,
            })  # fmt: skip
            e["alerts"] += 1
            e["markets"].add(a.market_id)
            e["rules"].add(a.rule_id)
            e["score_sum"] += a.score
            e["flagged_usdc"] += _flagged_usdc(a)
    rows = sorted(by_wallet.values(), key=lambda e: (-e["score_sum"], e["wallet"]))[:limit]
    for e in rows:
        e["markets"], e["rules"] = len(e["markets"]), sorted(e["rules"])
        e["score_sum"] = round(e["score_sum"], 3)
    return rows


def build_report(con, loaded: LoadedRules, result: RunResult, limit: int = 20) -> dict[str, Any]:
    data_summary = dict(zip(
        ["trades", "markets", "resolved_markets", "wallets", "first_trade", "last_trade"],
        con.execute("""SELECT (SELECT count(*) FROM trades), (SELECT count(*) FROM markets),
                              (SELECT count(*) FROM markets WHERE winning_outcome_index IS NOT NULL),
                              (SELECT count(DISTINCT wallet) FROM trades),
                              (SELECT min(timestamp) FROM trades), (SELECT max(timestamp) FROM trades)""").fetchone(),
        strict=True,
    ))  # fmt: skip
    return {
        "run_id": result.run_id,
        "config_hash": result.config_hash,
        "window": {
            "start": result.window.start, "end": result.window.end,
            "condition_ids": result.window.condition_ids,
        },  # fmt: skip
        "data": data_summary,
        "alerts_per_rule": result.per_rule,
        "calibration": {r.rule_id: calibration_for_rule(con, loaded, r.rule_id, result) for r in loaded.rules},
        "top_markets": top_markets(con, result, limit),
        "top_wallets": top_wallets(result, limit),
        "disclaimer": DISCLAIMER,
    }


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def _num(x: float | None, fmt: str = ".2f") -> str:
    return "n/a" if x is None else format(x, fmt)


def render_markdown(report: dict[str, Any]) -> str:
    d = report["data"]
    out = [
        f"# Backtest report `{report['run_id']}`",
        "",
        f"> {report['disclaimer']}",
        "",
        f"- Rules config hash: `{report['config_hash']}` (full config stored in the `rule_runs` table)",
        f"- Window: {report['window']['start'] or 'all'} to {report['window']['end'] or 'all'}",
        f"- Data: {d['trades']:,} trades, {d['markets']:,} markets ({d['resolved_markets']:,} resolved), "
        f"{d['wallets']:,} wallets, {d['first_trade']} to {d['last_trade']}",
        "",
        "## Alerts per rule",
        "",
        "| Rule | Alerts |",
        "|---|---:|",
        *[f"| `{k}` | {v:,} |" for k, v in report["alerts_per_rule"].items()],
        "",
        "## Calibration: flagged positions vs baseline",
        "",
        "A position bought at price p should win about p of the time. *Lift* is actual wins "
        "divided by the wins implied by entry prices; ~1.0 is what an ordinary market produces.",
        "",
    ]
    for rule_id, cal in report["calibration"].items():
        if not cal:
            continue
        out += [
            f"### `{rule_id}`",
            "",
            f"Baseline: {cal['baseline_label']}.",
            "",
            "| Group | Positions | Wins | Win rate | Implied win rate | Lift | USDC |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for label in ("flagged", "baseline"):
            c = cal[label]
            out.append(
                f"| {label} | {c['positions']:,} | {c['wins']:,} | {_pct(c['win_rate'])} | "
                f"{_pct(c['implied_win_rate'])} | {_num(c['lift'])} | {c['usdc']:,.0f} |"
            )
        if rule_id == "pre_resolution_concentration":
            out += ["", "Every flagged position won by construction; compare the baseline's win rate."]
        if rule_id == "improbable_accuracy":
            out += ["", "Flagged wallets were chosen for their high win rate, so their lift is high by "
                    "construction; the question is how many there are and how they look on review."]
        out.append("")
    out += [
        "## Top flagged markets",
        "",
        "| Market | Question | Alerts | Wallets | Rules | Score sum | Max score | Flagged USDC |",
        "|---|---|---:|---:|---|---:|---:|---:|",
        *[
            f"| `{m['condition_id'][:12]}…` | {(m['question'] or '').replace('|', '/')[:70]} | {m['alerts']} | "
            f"{m['wallets']} | {', '.join(m['rules'])} | {m['score_sum']:.2f} | {m['max_score']:.2f} | "
            f"{m['flagged_usdc']:,.0f} |"
            for m in report["top_markets"]
        ],
        "",
        "## Top flagged wallets",
        "",
        "| Wallet | Alerts | Markets | Rules | Score sum | Flagged USDC |",
        "|---|---:|---:|---|---:|---:|",
        *[
            f"| `{w['wallet']}` | {w['alerts']} | {w['markets']} | {', '.join(w['rules'])} | "
            f"{w['score_sum']:.2f} | {w['flagged_usdc']:,.0f} |"
            for w in report["top_wallets"]
        ],
        "",
    ]
    return "\n".join(out)


def write_report(out_dir: Path, report: dict[str, Any], result: RunResult) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text(render_markdown(report))
    (out_dir / "report.json").write_text(json.dumps(report, indent=1, default=str))
    alerts = [a.model_dump() for a in sorted(result.alerts, key=lambda a: -a.score)]
    (out_dir / "alerts.json").write_text(json.dumps(alerts, indent=1, default=str))
    return out_dir / "report.md"
