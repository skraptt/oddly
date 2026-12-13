"""Combine backtests over several market samples (strata) into one estimate,
and compare winning with losing late long-shot positions.

Why strata
----------
A sample picked for surprise outcomes (`find-surprises`) is where rule 2 can
fire, but in it nearly every late long shot wins by selection. A random sample
of the other scanned markets (`--save-controls`) is the counterweight. Each
stratum is a database plus the share of the scanned population it stands for
(e.g. 91/3000 for the surprises, 2909/3000 for the rest). A position counts
with weight share / (resolved markets in its sample), so the totals estimate
"per scanned market" rates for the whole population.

Winners vs losers
-----------------
Rule 2 only looks at buys of the eventual winner, so its own win rate is 100%
by construction and says nothing. The question it can be asked is whether
late long-shot positions on the winning side look different from those on the
losing side, in the same window before the same deciding time. If size,
timing, share of the window's long-shot flow or the wallet's past behaviour
make a position more likely to win than its price implies, that is what a
rule could use. Lift (wins / price-implied wins) is shown per bucket with a
bootstrap interval that resamples markets within each stratum.

A bucket with lift above the overall lift is a lead, not a finding: buys in
the last hour before the deciding time, for example, include fast reactions to
public news by construction.
"""

from __future__ import annotations

import json
import random
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import duckdb

from oddly.backtest.report import DISCLAIMER, calibration_for_rule
from oddly.backtest.runner import run_rules
from oddly.rules import LoadedRules, RunWindow

R2 = "pre_resolution_concentration"


def parse_share(text: str) -> float:
    """'91/3000' or '0.03' -> float in (0, 1]."""
    share = float(Fraction(text))
    if not 0 < share <= 1:
        raise ValueError(f"population share must be in (0, 1], got {text}")
    return share


@dataclass
class Stratum:
    name: str
    con: duckdb.DuckDBPyConnection
    share: float
    markets: int = 0
    calibration: dict[str, Any] = field(default_factory=dict)
    positions: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None

    @property
    def weight(self) -> float:
        """Weight of one position: this stratum's share per sampled market."""
        return self.share / self.markets if self.markets else 0.0


def late_longshot_positions(con: duckdb.DuckDBPyConnection, loaded: LoadedRules) -> list[dict[str, Any]]:
    """Rule 2's baseline positions, with the features compared below.

    One row per (wallet, market, token) of buys below max_entry_price within
    window_hours before the deciding time, at least min_position_usdc in total,
    either outcome. Wallet history features are only known for wallets whose
    complete history was loaded (ingest_coverage scope 'wallet').
    """
    rule = next(r for r in loaded.rules if r.rule_id == R2)
    c = rule.config
    table = rule.build_deciding_times(con)
    rows = con.execute(
        f"""
        WITH buys AS (
            SELECT t.wallet, t.condition_id, t.token_id, t.size, t.price, t.timestamp, d.deciding_time,
                   t.token_id = m.token_ids[m.winning_outcome_index + 1] AS won
            FROM trades t JOIN markets m USING (condition_id) JOIN {table} d USING (condition_id)
            WHERE t.side = 'BUY' AND m.winning_outcome_index IS NOT NULL AND d.deciding_time IS NOT NULL
              AND t.price < ? AND t.timestamp < d.deciding_time
              AND t.timestamp >= d.deciding_time - to_seconds(CAST(? * 3600 AS BIGINT))
        ),
        flow AS (SELECT condition_id, token_id, sum(size * price) AS flow_usdc FROM buys GROUP BY ALL),
        pos AS (
            SELECT wallet, condition_id, token_id, won,
                   sum(size * price) / sum(size) AS avg_price, sum(size * price) AS usdc,
                   min(timestamp) AS first_buy, max(timestamp) AS last_buy,
                   any_value(deciding_time) AS deciding_time, count(*) AS n_trades
            FROM buys GROUP BY wallet, condition_id, token_id, won
            HAVING sum(size * price) >= ?
        )
        SELECT p.*, p.usdc / f.flow_usdc AS flow_share,
               date_diff('second', p.last_buy, p.deciding_time) / 3600.0 AS hours_before,
               cov.key IS NOT NULL AS history_complete,
               (SELECT min(h.timestamp) FROM trades h WHERE h.wallet = p.wallet) AS wallet_first_trade,
               (SELECT count(DISTINCT h.condition_id) FROM trades h
                 WHERE h.wallet = p.wallet AND h.timestamp < p.first_buy) AS prior_markets
        FROM pos p JOIN flow f USING (condition_id, token_id)
        LEFT JOIN (SELECT DISTINCT key FROM ingest_coverage WHERE scope = 'wallet') cov ON cov.key = p.wallet
        ORDER BY p.condition_id, p.wallet, p.token_id
        """,
        [c.max_entry_price, c.window_hours, c.min_position_usdc],
    ).fetchall()
    cols = [d[0] for d in con.description]
    return [dict(zip(cols, r, strict=True)) for r in rows]


def resolved_markets(con: duckdb.DuckDBPyConnection) -> int:
    return con.execute("SELECT count(*) FROM markets WHERE winning_outcome_index IS NOT NULL").fetchone()[0]


# ----------------------------------------------------------------------------- buckets


def _bucket(edges: list[float], labels: list[str]) -> Callable[[float], str]:
    def f(x: float) -> str:
        for edge, label in zip(edges, labels, strict=False):
            if x < edge:
                return label
        return labels[-1]

    return f


def wallet_history(p: dict[str, Any], new_days: float = 7) -> str:
    if not p["history_complete"]:
        return "history not loaded"
    age = (p["first_buy"] - p["wallet_first_trade"]).total_seconds() / 86400
    return f"new (<= {new_days:g}d)" if age <= new_days else "established"


FEATURES: dict[str, tuple[str, Callable[[dict[str, Any]], str], list[str]]] = {
    "size": (
        "position size (USDC)",
        lambda p: _bucket([2000, 10000], ["500-2k", "2k-10k", "10k+"])(p["usdc"]),
        ["500-2k", "2k-10k", "10k+"],
    ),
    "price": (
        "average entry price",
        lambda p: _bucket([0.05, 0.10], ["< 0.05", "0.05-0.10", "0.10-0.20"])(p["avg_price"]),
        ["< 0.05", "0.05-0.10", "0.10-0.20"],
    ),
    "timing": (
        "last buy, hours before the deciding time",
        lambda p: _bucket([1, 6, 24], ["< 1h", "1-6h", "6-24h", "24-48h"])(p["hours_before"]),
        ["< 1h", "1-6h", "6-24h", "24-48h"],
    ),
    "flow_share": (
        "share of the window's long-shot buying of that outcome",
        lambda p: _bucket([0.10, 0.50], ["< 10%", "10-50%", ">= 50%"])(p["flow_share"]),
        ["< 10%", "10-50%", ">= 50%"],
    ),
    "wallet": (
        "wallet history (complete histories only)",
        wallet_history,
        ["new (<= 7d)", "established", "history not loaded"],
    ),
    "repeat": (
        "wallet's late long shots in other sampled markets",
        lambda p: p["repeat"],
        ["none", "elsewhere, none won", "elsewhere, one won"],
    ),
}


def tag_repeats(strata: list[Stratum]) -> None:
    """Leave-one-out: does the wallet hold such positions in other sampled markets, and did any win?"""
    by_wallet: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in strata:
        for p in s.positions:
            by_wallet[p["wallet"]].append(p)
    for ps in by_wallet.values():
        for p in ps:
            others = [q for q in ps if q["condition_id"] != p["condition_id"]]
            p["repeat"] = (
                "none" if not others else "elsewhere, one won" if any(q["won"] for q in others) else "elsewhere, none won"
            )


# ----------------------------------------------------------------------------- weighted stats


def _weighted(rows: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
    w = sum(wt for wt, _ in rows)
    wins = sum(wt for wt, p in rows if p["won"])
    exp = sum(wt * p["avg_price"] for wt, p in rows)
    return {
        "positions": len(rows),
        "wins": sum(1 for _, p in rows if p["won"]),
        "positions_per_market": w,
        "win_rate": wins / w if w else None,
        "implied_win_rate": exp / w if w else None,
        "lift": wins / exp if exp else None,
    }


def _lift_interval(
    strata: list[Stratum], keep: Callable[[dict[str, Any]], bool], reps: int, seed: int
) -> tuple[float, float] | None:
    """90% bootstrap interval of the weighted lift, resampling markets within each stratum."""
    rng = random.Random(seed)
    groups = []
    for s in strata:
        by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in s.positions:
            if keep(p):
                by_market[p["condition_id"]].append(p)
        # Markets with no position still count: they are drawn as empty.
        markets = list(by_market.values()) + [[]] * max(0, s.markets - len(by_market))
        groups.append((s.weight, markets))
    lifts = []
    for _ in range(reps):
        wins = exp = 0.0
        for weight, markets in groups:
            for _ in range(len(markets)):
                for p in rng.choice(markets):
                    wins += weight * p["won"]
                    exp += weight * p["avg_price"]
        if exp:
            lifts.append(wins / exp)
    if len(lifts) < reps * 0.9:
        return None
    lifts.sort()
    return lifts[int(0.05 * len(lifts))], lifts[int(0.95 * len(lifts)) - 1]


def compare_late_longshots(strata: list[Stratum], reps: int = 1000, seed: int = 0) -> dict[str, Any]:
    tag_repeats(strata)
    weighted = [(s.weight, p) for s in strata for p in s.positions]
    out: dict[str, Any] = {
        "overall": _weighted(weighted) | {"lift_90": _lift_interval(strata, lambda p: True, reps, seed)},
        "features": {},
    }
    for key, (label, fn, order) in FEATURES.items():
        buckets = []
        for value in order:
            rows = [(w, p) for w, p in weighted if fn(p) == value]
            if not rows:
                continue
            stats = _weighted(rows)
            stats["lift_90"] = _lift_interval(strata, lambda p, fn=fn, v=value: fn(p) == v, reps, seed)
            buckets.append({"bucket": value} | stats)
        out["features"][key] = {"label": label, "buckets": buckets}
    return out


def combine_calibration(strata: list[Stratum]) -> dict[str, Any]:
    """Weighted flagged/baseline calibration per rule across strata."""
    out: dict[str, Any] = {}
    for rule_id in strata[0].calibration:
        out[rule_id] = {"baseline_label": strata[0].calibration[rule_id].get("baseline_label")}
        for group in ("flagged", "baseline"):
            parts = [(s.weight, s.calibration[rule_id][group]) for s in strata if s.calibration.get(rule_id)]
            pos = sum(w * c["positions"] for w, c in parts)
            wins = sum(w * c["wins"] for w, c in parts)
            exp = sum(w * c["expected_wins"] for w, c in parts)
            out[rule_id][group] = {
                "positions": sum(c["positions"] for _, c in parts),
                "wins": sum(c["wins"] for _, c in parts),
                "positions_per_market": pos,
                "win_rate": wins / pos if pos else None,
                "implied_win_rate": exp / pos if pos else None,
                "lift": wins / exp if exp else None,
            }
    return out


def build_strata_report(strata: list[Stratum], loaded: LoadedRules, reps: int = 1000, seed: int = 0) -> dict[str, Any]:
    for s in strata:
        s.markets = resolved_markets(s.con)
        result = run_rules(s.con, loaded, RunWindow())
        s.run_id = result.run_id
        s.calibration = {r.rule_id: calibration_for_rule(s.con, loaded, r.rule_id, result) for r in loaded.rules}
        s.positions = late_longshot_positions(s.con, loaded) if any(r.rule_id == R2 for r in loaded.rules) else []
    return {
        "config_hash": loaded.config_hash,
        "strata": [
            {"name": s.name, "share": s.share, "resolved_markets": s.markets, "run_id": s.run_id,
             "late_longshot_positions": len(s.positions)}
            for s in strata
        ],  # fmt: skip
        "calibration": combine_calibration(strata),
        "late_longshots": compare_late_longshots(strata, reps, seed) if any(s.positions for s in strata) else None,
        "bootstrap": {"reps": reps, "seed": seed},
        "disclaimer": DISCLAIMER,
    }


# ----------------------------------------------------------------------------- rendering


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def _num(x: float | None, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def _interval(iv: list[float] | tuple[float, float] | None) -> str:
    return "n/a" if not iv else f"{iv[0]:.2f}-{iv[1]:.2f}"


def render_strata_markdown(r: dict[str, Any]) -> str:
    out = [f"# Stratified backtest (rules config `{r['config_hash']}`)", "", f"> {r['disclaimer']}", ""]
    out += ["## Strata", "", "| Stratum | Population share | Resolved markets | Run | Late long-shot positions |",
            "|---|---:|---:|---|---:|"]  # fmt: skip
    for s in r["strata"]:
        out.append(f"| {s['name']} | {s['share']:.2%} | {s['resolved_markets']} | `{s['run_id']}` | "
                   f"{s['late_longshot_positions']} |")  # fmt: skip
    out += ["", "Rates below are weighted to the whole population: each position counts with its stratum's "
            "share divided by the markets sampled from it.", ""]  # fmt: skip

    out += ["## Calibration per rule", ""]
    for rule_id, cal in r["calibration"].items():
        out += [f"### `{rule_id}`", "", f"Baseline: {cal['baseline_label']}.", "",
                "| Group | Positions (raw) | Wins (raw) | Per market | Win rate | Implied | Lift |",
                "|---|---:|---:|---:|---:|---:|---:|"]  # fmt: skip
        for g in ("flagged", "baseline"):
            c = cal[g]
            out.append(f"| {g} | {c['positions']:,} | {c['wins']:,} | {_num(c['positions_per_market'], 3)} | "
                       f"{_pct(c['win_rate'])} | {_pct(c['implied_win_rate'])} | {_num(c['lift'])} |")  # fmt: skip
        out.append("")

    ll = r.get("late_longshots")
    if ll:
        o = ll["overall"]
        out += ["## Rule 2: winning vs losing late long-shot positions", "",
                "All positions rule 2's baseline covers (either outcome). Lift = wins / price-implied wins; "
                "the 90% interval resamples markets within each stratum. A bucket stands out only if its "
                "interval clears the overall lift.", "",
                f"Overall: {o['positions']} positions, {o['wins']} won; weighted win rate {_pct(o['win_rate'])} "
                f"vs implied {_pct(o['implied_win_rate'])}, lift {_num(o['lift'])} "
                f"(90%: {_interval(o['lift_90'])}).", ""]  # fmt: skip
        for f in ll["features"].values():
            out += [f"### {f['label'].capitalize()}", "",
                    "| Bucket | Positions | Won | Win rate | Implied | Lift | 90% interval |",
                    "|---|---:|---:|---:|---:|---:|---|"]  # fmt: skip
            for b in f["buckets"]:
                out.append(f"| {b['bucket']} | {b['positions']} | {b['wins']} | {_pct(b['win_rate'])} | "
                           f"{_pct(b['implied_win_rate'])} | {_num(b['lift'])} | {_interval(b['lift_90'])} |")  # fmt: skip
            out.append("")
    return "\n".join(out) + "\n"


def write_strata_report(out_dir: Path, report: dict[str, Any]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "strata.json").write_text(json.dumps(report, indent=1, default=_json_default))
    path = out_dir / "strata.md"
    path.write_text(render_strata_markdown(report))
    return path


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, tuple):
        return list(o)
    raise TypeError(type(o))
