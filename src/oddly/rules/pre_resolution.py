"""Rule 2: pre-resolution concentration.

Flags a wallet in a resolved market when its buys of the winning outcome,
priced below `max_entry_price` and made within `window_hours` before the
deciding time, add up to at least `min_position_usdc`.

The deciding time
-----------------
The moment the outcome became known. Formal resolution usually comes hours or
days after that (the result is announced, the price goes to ~1, and the oracle
settles later), so a window counted back from `resolved_at` mostly covers
trading after the outcome was public. The deciding time is therefore, in order:

1. a per-market override from the config (`deciding_time_overrides`);
2. with `deciding_time_method: price`, the price-implied time: the start of the
   final uninterrupted run in which the winning outcome trades at or above
   `price_decided_threshold` until resolution. Trades smaller than
   `price_min_trade_usdc` are ignored so dust cannot move it. The winning
   outcome's price is read from its own trades, and as 1 - price from trades of
   the other outcome (binary markets);
3. the market's `resolved_at`;
4. with `use_end_date_if_unresolved`, its scheduled `end_date`.

Which one applied, and its value, is in each alert's evidence. Markets with no
deciding time are skipped. A market whose winner was never below the threshold
gets a deciding time at its first trade, so nothing in it can be flagged: the
outcome was never in doubt.

A low price is the market's own estimate that the outcome was unlikely. Buying
it heavily just before the outcome became known, and being right, is what this
rule surfaces. It is not by itself evidence of anything: late news and luck
produce the same pattern.

Score = weighted mean of four factors in [0, 1], weights in `score_weights`:
  size    log-scaled position USDC, 0 at min_position_usdc, 1 at saturation
  price   1 - avg entry price / max_entry_price (cheaper = less expected)
  timing  1 - hours before deciding time (of the last buy) / window_hours
  repeat  the wallet's excess late long-shot wins in *other* loaded markets
          (positions meeting the same thresholds): wins minus the wins their
          entry prices imply, / repeat_saturate_wins, clipped to [0, 1]. A
          wallet that buys many late long shots and wins as often as priced
          gets 0, however many wins it has.

All four factors are always reported in the evidence, whatever their weight.
The default weights come from the stratified backtest (docs/methodology.md):
long shots bought in the last hour won far less often than their price implied
(lift 0.24), so timing carries no weight; wallets that had also won a late long
shot elsewhere did better than the rest (lift 1.65 vs 0.72, not yet
significant), so repeat does. The repeat factor depends on which markets are
loaded: the evidence lists the other markets it counted.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

import duckdb
from pydantic import Field, field_validator

from oddly.ingest.normalize import to_utc_naive
from oddly.models import Alert
from oddly.rules.base import (
    Rule,
    RuleConfig,
    RunWindow,
    build_complete_markets,
    linear_down,
    log_scale,
    trades_evidence,
    window_sql,
)

DECIDING_TABLE = "r2_deciding_times"


class PreResolutionConfig(RuleConfig):
    max_entry_price: float
    window_hours: float
    min_position_usdc: float
    saturate_position_usdc: float
    deciding_time_method: Literal["price", "resolved_at"] = "price"
    price_decided_threshold: float = 0.90
    price_min_trade_usdc: float = 10.0
    use_end_date_if_unresolved: bool = False
    deciding_time_overrides: dict[str, datetime] = {}
    # Only markets whose whole trade flow is loaded: the deciding time is read
    # from the price path, and a market holding only some wallets' trades has
    # a gappy one.
    require_complete_market: bool = True
    history_start_month: str = "2022-11"
    score_weights: dict[Literal["size", "price", "timing", "repeat"], float] = {
        "size": 1.0, "price": 1.0, "timing": 1.0, "repeat": 0.0,
    }  # fmt: skip
    repeat_saturate_wins: int = Field(2, ge=1)

    @field_validator("score_weights")
    @classmethod
    def _positive_total(cls, w: dict[str, float]) -> dict[str, float]:
        if any(v < 0 for v in w.values()) or sum(w.values()) <= 0:
            raise ValueError("score_weights must be >= 0 and not all 0")
        return w


class PreResolutionConcentration(Rule):
    rule_id = "pre_resolution_concentration"
    config_model = PreResolutionConfig
    config: PreResolutionConfig

    def build_deciding_times(self, con: duckdb.DuckDBPyConnection) -> str:
        """Create a temp table (condition_id, deciding_time, deciding_time_source)
        for every resolved market, and return its name. The report reuses it."""
        c = self.config
        overrides = [
            (cid.lower(), to_utc_naive(ts.isoformat())) for cid, ts in c.deciding_time_overrides.items()
        ]
        con.execute("CREATE OR REPLACE TEMP TABLE r2_overrides (condition_id VARCHAR, deciding_time TIMESTAMP)")
        if overrides:
            con.executemany("INSERT INTO r2_overrides VALUES (?, ?)", overrides)
        thr = c.price_decided_threshold
        complete = build_complete_markets(con, c.history_start_month)
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE {DECIDING_TABLE} AS
            WITH m AS (
                SELECT condition_id, resolved_at, end_date, winning_outcome_index,
                       token_ids[winning_outcome_index + 1] AS winning_token
                FROM markets WHERE winning_outcome_index IS NOT NULL
                  AND (NOT ? OR condition_id IN (SELECT condition_id FROM {complete}))
            ),
            px AS (  -- winner-implied price of every non-dust trade up to resolution
                SELECT t.condition_id, t.timestamp,
                       CASE WHEN t.token_id = m.winning_token
                                 OR (t.outcome_index IS NOT NULL AND t.outcome_index = m.winning_outcome_index)
                            THEN t.price ELSE 1 - t.price END AS win_px
                FROM trades t JOIN m USING (condition_id)
                WHERE t.size * t.price >= ?
                  AND (m.resolved_at IS NULL OR t.timestamp <= m.resolved_at)
            ),
            last_below AS (
                SELECT condition_id, max(timestamp) FILTER (WHERE win_px < ?) AS last_below
                FROM px GROUP BY 1
            ),
            price_time AS (
                SELECT px.condition_id, min(px.timestamp) AS price_decided_at
                FROM px JOIN last_below lb USING (condition_id)
                WHERE px.win_px >= ? AND (lb.last_below IS NULL OR px.timestamp > lb.last_below)
                GROUP BY 1
            )
            SELECT m.condition_id,
                   coalesce(o.deciding_time,
                            CASE WHEN ? THEN p.price_decided_at END,
                            m.resolved_at,
                            CASE WHEN ? THEN m.end_date END) AS deciding_time,
                   CASE WHEN o.deciding_time IS NOT NULL THEN 'config override'
                        WHEN ? AND p.price_decided_at IS NOT NULL
                             THEN 'price: winner traded >= {thr:g} from here until resolution'
                        WHEN m.resolved_at IS NOT NULL THEN 'resolved_at'
                        WHEN ? AND m.end_date IS NOT NULL THEN 'end_date (resolution time unknown)'
                   END AS deciding_time_source,
                   m.resolved_at
            FROM m
            LEFT JOIN r2_overrides o USING (condition_id)
            LEFT JOIN price_time p USING (condition_id)
            """,
            [
                c.require_complete_market,
                c.price_min_trade_usdc, thr, thr,
                c.deciding_time_method == "price", c.use_end_date_if_unresolved,
                c.deciding_time_method == "price", c.use_end_date_if_unresolved,
            ],
        )  # fmt: skip
        return DECIDING_TABLE

    def run(self, con: duckdb.DuckDBPyConnection, window: RunWindow) -> list[Alert]:
        c = self.config
        table = self.build_deciding_times(con)
        where, params = window_sql(window, "d.deciding_time", "d.condition_id")
        rows = con.execute(
            f"""
            WITH mk AS (
                SELECT m.condition_id, m.question, m.slug, m.winning_outcome, m.winning_outcome_index,
                       m.token_ids[m.winning_outcome_index + 1] AS winning_token,
                       d.deciding_time, d.deciding_time_source, d.resolved_at
                FROM markets m JOIN {table} d USING (condition_id)
                WHERE d.deciding_time IS NOT NULL {where}
            ),
            buys AS (
                SELECT t.trade_id, t.wallet, t.timestamp, t.price, t.size, mk.*,
                       date_diff('second', t.timestamp, mk.deciding_time) / 3600.0 AS hours_before
                FROM trades t JOIN mk USING (condition_id)
                WHERE t.side = 'BUY'
                  AND t.price < ?
                  AND t.timestamp < mk.deciding_time
                  AND t.timestamp >= mk.deciding_time - to_seconds(CAST(? * 3600 AS BIGINT))
                  AND (t.outcome_index = mk.winning_outcome_index OR t.token_id = mk.winning_token)
            )
            SELECT wallet, condition_id,
                   any_value(question) AS question, any_value(slug) AS slug,
                   any_value(winning_outcome) AS winning_outcome,
                   any_value(deciding_time) AS deciding_time,
                   any_value(deciding_time_source) AS deciding_time_source,
                   any_value(resolved_at) AS resolved_at,
                   sum(size * price) AS notional, sum(size) AS shares,
                   min(hours_before) AS hours_before_last, max(hours_before) AS hours_before_first,
                   list(trade_id) AS trade_ids
            FROM buys
            GROUP BY wallet, condition_id
            HAVING sum(size * price) >= ?
            ORDER BY condition_id, wallet
            """,
            [*params, c.max_entry_price, c.window_hours, c.min_position_usdc],
        )
        cols = [d[0] for d in rows.description]
        found = [dict(zip(cols, r, strict=True)) for r in rows.fetchall()]
        history = self._late_longshot_history(con, table, sorted({r["wallet"] for r in found}))
        return [self._alert(con, r, history.get(r["wallet"], [])) for r in found]

    def _late_longshot_history(
        self, con: duckdb.DuckDBPyConnection, table: str, wallets: list[str]
    ) -> dict[str, list[dict]]:
        """Every late long-shot position (either outcome, same thresholds) of
        these wallets in all loaded resolved markets, whatever the run window."""
        if not wallets:
            return {}
        c = self.config
        rows = con.execute(
            f"""
            SELECT t.wallet, t.condition_id,
                   t.token_id = m.token_ids[m.winning_outcome_index + 1] AS won,
                   sum(t.size * t.price) AS usdc, sum(t.size * t.price) / sum(t.size) AS avg_price
            FROM trades t JOIN markets m USING (condition_id) JOIN {table} d USING (condition_id)
            WHERE t.wallet IN (SELECT unnest(?)) AND t.side = 'BUY'
              AND m.winning_outcome_index IS NOT NULL AND d.deciding_time IS NOT NULL
              AND t.price < ? AND t.timestamp < d.deciding_time
              AND t.timestamp >= d.deciding_time - to_seconds(CAST(? * 3600 AS BIGINT))
            GROUP BY ALL HAVING sum(t.size * t.price) >= ?
            ORDER BY t.wallet, t.condition_id, won
            """,
            [wallets, c.max_entry_price, c.window_hours, c.min_position_usdc],
        )
        out: dict[str, list[dict]] = {}
        for w, cid, won, usdc, avg in rows.fetchall():
            out.setdefault(w, []).append(
                {"condition_id": cid, "won": won, "position_usdc": round(usdc, 2), "avg_entry_price": round(avg, 4)}
            )
        return out

    def _alert(self, con: duckdb.DuckDBPyConnection, r: dict, history: list[dict]) -> Alert:
        c = self.config
        avg_price = r["notional"] / r["shares"]
        payout = r["shares"]  # each winning share redeems for 1 USDC
        elsewhere = [h for h in history if h["condition_id"] != r["condition_id"]]
        wins_elsewhere = sum(1 for h in elsewhere if h["won"])
        expected_elsewhere = sum(h["avg_entry_price"] for h in elsewhere)
        excess = wins_elsewhere - expected_elsewhere
        factors = {
            "size": round(log_scale(r["notional"], c.min_position_usdc, c.saturate_position_usdc), 4),
            "price": round(linear_down(avg_price, c.max_entry_price), 4),
            "timing": round(linear_down(r["hours_before_last"], c.window_hours), 4),
            "repeat": round(max(0.0, min(1.0, excess / c.repeat_saturate_wins)), 4),
        }
        weights = {k: c.score_weights.get(k, 0.0) for k in factors}
        score = sum(factors[k] * weights[k] for k in factors) / sum(weights.values())
        summary = (
            f"Bought {r['notional']:,.0f} USDC of '{r['winning_outcome']}' at an average "
            f"{avg_price:.3f} (implied {avg_price:.1%}) between {r['hours_before_first']:.1f}h and "
            f"{r['hours_before_last']:.1f}h before the deciding time ({r['deciding_time_source']}); "
            f"that outcome won (payout {payout:,.0f} USDC)."
        )
        if elsewhere:
            summary += (
                f" The wallet also has {len(elsewhere)} late long-shot position(s) in other loaded markets:"
                f" {wins_elsewhere} won, {expected_elsewhere:.1f} expected from their prices."
            )
        return self.make_alert(
            market_id=r["condition_id"],
            wallets=[r["wallet"]],
            trade_ids=r["trade_ids"],
            score=score,
            evidence={
                "summary": summary,
                "market": {
                    "condition_id": r["condition_id"], "question": r["question"], "slug": r["slug"],
                    "winning_outcome": r["winning_outcome"],
                },  # fmt: skip
                "measured": {
                    "wallet": r["wallet"],
                    "deciding_time": r["deciding_time"],
                    "deciding_time_source": r["deciding_time_source"],
                    "resolved_at": r["resolved_at"],
                    "position_usdc": round(r["notional"], 2),
                    "position_shares": round(r["shares"], 4),
                    "avg_entry_price": round(avg_price, 4),
                    "payout_usdc": round(payout, 2),
                    "profit_usdc": round(payout - r["notional"], 2),
                    "hours_before_first_buy": round(r["hours_before_first"], 2),
                    "hours_before_last_buy": round(r["hours_before_last"], 2),
                },
                "late_longshots_elsewhere": elsewhere,
                "score_factors": factors,
                "score_weights": weights,
                "trades": trades_evidence(con, r["trade_ids"]),
            },
        )
