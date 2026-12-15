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

Each bucket is also tested against the rest of the positions (the ratio of the
two lifts, paired bootstrap), and the p-values are Holm-corrected for the number
of buckets compared (see `oddly.backtest.stats`). A bucket that holds after
correction is still a lead, not a finding: buys in the last hour before the
deciding time, for example, include fast reactions to public news by
construction.
"""

from __future__ import annotations

import json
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
from oddly.backtest.stats import MarketBootstrap, holm, lift_interval, min_detectable_lift, ratio_test, subtract
from oddly.backtest.stats import by_market as per_market
from oddly.rules import LoadedRules, RunWindow
from oddly.scoring.market_risk import assess_markets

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
    market_ids: list[str] = field(default_factory=list)
    # Restrict the stratum to these markets (a random subset of its sample); None = all.
    only_markets: list[str] | None = None
    calibration: dict[str, Any] = field(default_factory=dict)
    positions: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None

    @property
    def weight(self) -> float:
        """Weight of one position: this stratum's share per sampled market."""
        return self.share / self.markets if self.markets else 0.0


def price_band(loaded: LoadedRules, band: tuple[float, float] | None) -> tuple[float, float]:
    """The entry-price band compared: rule 2's (0, max_entry_price) unless another is given."""
    if band is not None:
        lo, hi = band
        if not 0 <= lo < hi <= 1:
            raise ValueError(f"price band must satisfy 0 <= low < high <= 1, got {band}")
        return lo, hi
    return 0.0, next(r for r in loaded.rules if r.rule_id == R2).config.max_entry_price


def price_buckets(band: tuple[float, float]) -> tuple[list[float], list[str]]:
    """Bucket edges and labels for the entry price: the historical buckets for rule 2's
    band below 0.20, thirds of the band otherwise."""
    lo, hi = band
    if lo == 0 and abs(hi - 0.20) < 1e-9:
        return [0.05, 0.10], ["< 0.05", "0.05-0.10", "0.10-0.20"]
    a, b = lo + (hi - lo) / 3, lo + 2 * (hi - lo) / 3
    return [a, b], [f"{lo:.2f}-{a:.2f}", f"{a:.2f}-{b:.2f}", f"{b:.2f}-{hi:.2f}"]


def late_longshot_positions(
    con: duckdb.DuckDBPyConnection, loaded: LoadedRules, band: tuple[float, float] | None = None
) -> list[dict[str, Any]]:
    """Rule 2's baseline positions, with the features compared below.

    One row per (wallet, market, token) of buys in the price band (default: below
    rule 2's max_entry_price) within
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
              AND t.price >= ? AND t.price < ? AND t.timestamp < d.deciding_time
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
               coalesce((SELECT m.event_slug FROM markets m WHERE m.condition_id = p.condition_id),
                        p.condition_id) AS event_key,
               date_diff('second', p.last_buy, p.deciding_time) / 3600.0 AS hours_before,
               cov.key IS NOT NULL AS history_complete,
               (SELECT min(h.timestamp) FROM trades h WHERE h.wallet = p.wallet) AS wallet_first_trade,
               (SELECT count(DISTINCT h.condition_id) FROM trades h
                 WHERE h.wallet = p.wallet AND h.timestamp < p.first_buy) AS prior_markets
        FROM pos p JOIN flow f USING (condition_id, token_id)
        LEFT JOIN (SELECT DISTINCT key FROM ingest_coverage WHERE scope = 'wallet') cov ON cov.key = p.wallet
        ORDER BY p.condition_id, p.wallet, p.token_id
        """,
        [*price_band(loaded, band), c.window_hours, c.min_position_usdc],
    ).fetchall()
    cols = [d[0] for d in con.description]
    return [dict(zip(cols, r, strict=True)) for r in rows]


def resolved_markets(con: duckdb.DuckDBPyConnection) -> list[str]:
    rows = con.execute(
        "SELECT condition_id FROM markets WHERE winning_outcome_index IS NOT NULL ORDER BY condition_id"
    ).fetchall()
    return [r[0] for r in rows]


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


def risk_tier(score: float | None) -> str:
    if score is None:
        return "not scored"
    return "high (>= 0.7)" if score >= 0.7 else "low (< 0.3)" if score < 0.3 else "middle (0.3-0.7)"


FEATURES: dict[str, tuple[str, Callable[[dict[str, Any]], str], list[str]]] = {
    "size": (
        "position size (USDC)",
        lambda p: _bucket([2000, 10000], ["500-2k", "2k-10k", "10k+"])(p["usdc"]),
        ["500-2k", "2k-10k", "10k+"],
    ),
    "price": (
        "average entry price",
        lambda p: p["price_bucket"],
        [],  # set from the band in compare_late_longshots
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
    "market_risk": (
        "market outcome-risk score (config/rules.yaml)",
        lambda p: risk_tier(p.get("market_risk")),
        ["high (>= 0.7)", "middle (0.3-0.7)", "low (< 0.3)", "not scored"],
    ),
    "repeat": (
        "wallet's late long shots in other sampled events",
        lambda p: p["repeat"],
        ["none", "elsewhere, none won", "elsewhere, one won"],
    ),
}


def tag_repeats(strata: list[Stratum]) -> None:
    """Leave-one-event-out: does the wallet hold such positions in markets of other sampled
    events, and did any win? Sibling markets of one event ("by June" / "by July") resolve
    together, so counting them would make the bucket predict its own outcome."""
    by_wallet: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in strata:
        for p in s.positions:
            by_wallet[p["wallet"]].append(p)
    for ps in by_wallet.values():
        for p in ps:
            event = p.get("event_key", p["condition_id"])
            others = [q for q in ps if q.get("event_key", q["condition_id"]) != event]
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


def bootstrap_for(strata: list[Stratum], reps: int, seed: int) -> MarketBootstrap:
    return MarketBootstrap([(s.market_ids, s.weight) for s in strata], reps, seed)


def _group_totals(boot: MarketBootstrap, strata: list[Stratum], keep: Callable[[dict[str, Any]], bool]):
    return boot.totals([per_market(p for p in s.positions if keep(p)) for s in strata])


def _test_dict(test: dict[str, Any] | None, point: float | None) -> dict[str, Any]:
    return {
        "ratio": point,
        "ratio_90": test["interval"] if test else None,
        "p": test["p"] if test else None,
    }


def compare_late_longshots(
    strata: list[Stratum],
    reps: int = 1000,
    seed: int = 0,
    boot: MarketBootstrap | None = None,
    band: tuple[float, float] = (0.0, 0.20),
) -> dict[str, Any]:
    tag_repeats(strata)
    edges, labels = price_buckets(band)
    for s in strata:
        for p in s.positions:
            p["price_bucket"] = _bucket(edges, labels)(p["avg_price"])
    boot = boot or bootstrap_for(strata, reps, seed)
    weighted = [(s.weight, p) for s in strata for p in s.positions]
    overall = _group_totals(boot, strata, lambda p: True)
    out: dict[str, Any] = {
        "overall": _weighted(weighted)
        | {"lift_90": lift_interval(overall), "min_detectable_lift": min_detectable_lift(overall)},
        "features": {},
    }
    tested: list[dict[str, Any]] = []
    for key, (label, fn, order) in FEATURES.items():
        if key == "price":
            order = labels
        buckets = []
        for value in order:
            rows = [(w, p) for w, p in weighted if fn(p) == value]
            if not rows:
                continue
            stats = _weighted(rows)
            inside = _group_totals(boot, strata, lambda p, fn=fn, v=value: fn(p) == v)
            stats["lift_90"] = lift_interval(inside)
            rest_rows = [(w, p) for w, p in weighted if fn(p) != value]
            if rest_rows:  # a bucket that holds everything has nothing to be compared with
                rest_lift = _weighted(rest_rows)["lift"]
                point = stats["lift"] / rest_lift if stats["lift"] is not None and rest_lift else None
                stats["vs_rest"] = _test_dict(ratio_test(inside, subtract(overall, inside)), point)
                tested.append(stats["vs_rest"])
            else:
                stats["vs_rest"] = None
            buckets.append({"bucket": value} | stats)
        out["features"][key] = {"label": label, "buckets": buckets}
    for t, p_adj in zip(tested, holm([t["p"] for t in tested]), strict=True):
        t["p_holm"] = p_adj
    out["comparisons"] = sum(1 for t in tested if t["p"] is not None)
    out["holding_after_correction"] = sum(1 for t in tested if t["p_holm"] is not None and t["p_holm"] < 0.10)
    return out


def combine_calibration(
    strata: list[Stratum], reps: int = 1000, seed: int = 0, boot: MarketBootstrap | None = None
) -> dict[str, Any]:
    """Weighted flagged/baseline calibration per rule across strata, with bootstrap intervals
    and a paired test of flagged lift / baseline lift."""
    boot = boot or bootstrap_for(strata, reps, seed)
    out: dict[str, Any] = {}
    for rule_id in strata[0].calibration:
        out[rule_id] = {"baseline_label": strata[0].calibration[rule_id].get("baseline_label")}
        totals = {}
        for group in ("flagged", "baseline"):
            parts = [(s.weight, s.calibration[rule_id][group]) for s in strata if s.calibration.get(rule_id)]
            pos = sum(w * c["positions"] for w, c in parts)
            wins = sum(w * c["wins"] for w, c in parts)
            exp = sum(w * c["expected_wins"] for w, c in parts)
            markets = [s.calibration.get(rule_id, {}).get("by_market", {}).get(group, {}) for s in strata]
            totals[group] = boot.totals(markets) if any(markets) else None
            out[rule_id][group] = {
                "positions": sum(c["positions"] for _, c in parts),
                "wins": sum(c["wins"] for _, c in parts),
                "positions_per_market": pos,
                "win_rate": wins / pos if pos else None,
                "implied_win_rate": exp / pos if pos else None,
                "lift": wins / exp if exp else None,
                "lift_90": lift_interval(totals[group]) if totals[group] else None,
                "min_detectable_lift": min_detectable_lift(totals[group]) if totals[group] else None,
            }
        f, b = out[rule_id]["flagged"], out[rule_id]["baseline"]
        if rule_id == R2:
            # Rule 2 only flags buys of the eventual winner: its win rate is 100% by construction.
            out[rule_id]["flagged_vs_baseline"] = None
            out[rule_id]["test_note"] = "not tested: rule 2 only flags the winning side, so it wins by construction"
        elif totals["flagged"] and totals["baseline"]:
            point = f["lift"] / b["lift"] if f["lift"] is not None and b["lift"] else None
            out[rule_id]["flagged_vs_baseline"] = _test_dict(ratio_test(totals["flagged"], totals["baseline"]), point)
        else:
            out[rule_id]["flagged_vs_baseline"] = None
            out[rule_id]["test_note"] = "not tested: no flagged positions"
    return out


def build_strata_report(
    strata: list[Stratum],
    loaded: LoadedRules,
    reps: int = 1000,
    seed: int = 0,
    band: tuple[float, float] | None = None,
) -> dict[str, Any]:
    has_r2 = any(r.rule_id == R2 for r in loaded.rules)
    lo_hi = price_band(loaded, band) if has_r2 else (0.0, 0.20)
    for s in strata:
        s.market_ids = resolved_markets(s.con)
        window = RunWindow()
        if s.only_markets is not None:
            keep = {m.lower() for m in s.only_markets}
            s.market_ids = [m for m in s.market_ids if m in keep]
            window = RunWindow(condition_ids=tuple(s.market_ids))
        s.markets = len(s.market_ids)
        result = run_rules(s.con, loaded, window)
        s.run_id = result.run_id
        s.calibration = {
            r.rule_id: calibration_for_rule(s.con, loaded, r.rule_id, result, with_markets=True) for r in loaded.rules
        }
        s.positions = late_longshot_positions(s.con, loaded, lo_hi) if has_r2 else []
        if s.only_markets is not None:
            ids = set(s.market_ids)
            s.positions = [p for p in s.positions if p["condition_id"] in ids]
        if loaded.market_risk is not None and s.positions:
            risk = assess_markets(s.con, loaded.market_risk, [p["condition_id"] for p in s.positions])
            for p in s.positions:
                p["market_risk"] = risk[p["condition_id"]]["score"]
                p["market_risk_category"] = risk[p["condition_id"]].get("category") or risk[p["condition_id"]]["source"]
    boot = bootstrap_for(strata, reps, seed)
    return {
        "config_hash": loaded.config_hash,
        "strata": [
            {"name": s.name, "share": s.share, "resolved_markets": s.markets, "run_id": s.run_id,
             "late_longshot_positions": len(s.positions), "market_subset": s.only_markets is not None}
            for s in strata
        ],  # fmt: skip
        "calibration": combine_calibration(strata, boot=boot),
        "late_longshots": compare_late_longshots(strata, boot=boot, band=lo_hi) if any(s.positions for s in strata) else None,
        "price_band": list(lo_hi),
        "bootstrap": {"reps": reps, "seed": seed, "unit": "market, within each stratum", "level": 0.90},
        "disclaimer": DISCLAIMER,
    }


# ----------------------------------------------------------------------------- rendering


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def _num(x: float | None, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def _p(x: float | None) -> str:
    return "n/a" if x is None else ("< 0.001" if x < 0.001 else f"{x:.3f}")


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

    out += ["## How to read the intervals", "",
            "Intervals are 90% bootstrap intervals that resample markets within each stratum "
            f"({r['bootstrap']['reps']} draws, seed {r['bootstrap']['seed']}), because positions in one market "
            "share its outcome. *Ratio* compares two lifts on the same draws: 1 means no difference. "
            "*p (Holm)* corrects for the number of comparisons; a difference holds only if it stays below 0.10. "
            "*Detectable* is the lift a group of that size would need before this sample could tell it from 1 "
            "(one-sided 5% test, 80% power).", ""]  # fmt: skip

    out += ["## Calibration per rule", ""]
    for rule_id, cal in r["calibration"].items():
        out += [f"### `{rule_id}`", "", f"Baseline: {cal['baseline_label']}.", "",
                "| Group | Positions (raw) | Wins (raw) | Per market | Win rate | Implied | Lift | 90% interval "
                "| Detectable |",
                "|---|---:|---:|---:|---:|---:|---:|---|---:|"]  # fmt: skip
        for g in ("flagged", "baseline"):
            c = cal[g]
            out.append(f"| {g} | {c['positions']:,} | {c['wins']:,} | {_num(c['positions_per_market'], 3)} | "
                       f"{_pct(c['win_rate'])} | {_pct(c['implied_win_rate'])} | {_num(c['lift'])} | "
                       f"{_interval(c.get('lift_90'))} | {_num(c.get('min_detectable_lift'))} |")  # fmt: skip
        t = cal.get("flagged_vs_baseline")
        if t:
            out += ["", f"Flagged vs baseline: ratio {_num(t['ratio'])} (90%: {_interval(t['ratio_90'])}), "
                    f"p = {_p(t['p'])}."]  # fmt: skip
        elif cal.get("test_note"):
            out += ["", f"Flagged vs baseline: {cal['test_note']}."]
        out.append("")

    ll = r.get("late_longshots")
    if ll:
        o = ll["overall"]
        lo, hi = r.get("price_band") or (0.0, 0.20)
        band_text = f"below {hi:.2f}" if lo == 0 else f"{lo:.2f}-{hi:.2f}"
        out += [f"## Rule 2: winning vs losing late positions, entry price {band_text}", "",
                "All late, large positions in this entry-price band (either outcome); rule 2 alerts on the "
                "winning ones below its max_entry_price. Lift = wins / price-implied wins. "
                "Each bucket is compared with the rest of the positions (*vs rest*).", "",
                f"Overall: {o['positions']} positions, {o['wins']} won; weighted win rate {_pct(o['win_rate'])} "
                f"vs implied {_pct(o['implied_win_rate'])}, lift {_num(o['lift'])} "
                f"(90%: {_interval(o['lift_90'])}). A group this size would need a lift of about "
                f"{_num(o.get('min_detectable_lift'))} to be told apart from 1.", "",
                f"{ll.get('holding_after_correction', 0)} of {ll.get('comparisons', 0)} bucket comparisons "
                "hold after Holm correction.", ""]  # fmt: skip
        for f in ll["features"].values():
            out += [f"### {f['label'].capitalize()}", "",
                    "| Bucket | Positions | Won | Win rate | Implied | Lift | 90% interval | vs rest | p | p (Holm) |",
                    "|---|---:|---:|---:|---:|---:|---|---|---:|---:|"]  # fmt: skip
            for b in f["buckets"]:
                v = b.get("vs_rest") or {}
                vs = f"{_num(v.get('ratio'))} ({_interval(v.get('ratio_90'))})" if v else "n/a"
                out.append(f"| {b['bucket']} | {b['positions']} | {b['wins']} | {_pct(b['win_rate'])} | "
                           f"{_pct(b['implied_win_rate'])} | {_num(b['lift'])} | {_interval(b['lift_90'])} | "
                           f"{vs} | {_p(v.get('p'))} | {_p(v.get('p_holm'))} |")  # fmt: skip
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
