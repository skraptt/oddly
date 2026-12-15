"""Rule 1: fresh wallet, single market.

Flags a position (one outcome of one market, all of a wallet's buys of it) when:

- the wallet's first trade anywhere was at most `max_wallet_age_days` before
  its first buy in this position,
- the wallet has traded at most `max_markets_traded` distinct markets, and
- the position is at least `min_position_usdc` and at least
  `min_size_vs_median` times the market's median taker trade.

"First trade" and "markets traded" are only meaningful if the wallet's whole
history is loaded. With `require_complete_history`, a wallet qualifies only if
its full history was ingested from the Data API after the position, or the
backfill covers every month from `history_start_month` through the position.

Score = rule_weight x mean of three factors in [0, 1]:
  size      log-scaled position / median, 0 at the threshold, 1 at saturation
  freshness 1 - wallet age at entry / max_wallet_age_days
  focus     1 - (markets_traded - 1) / max_markets_traded

`rule_weight` (default 1) scales the whole rule against the others. The
backtest with wallet histories found that flagged positions win as priced or
worse (docs/methodology.md, Rule 1), so the shipped config sets it low: the
alert still describes a new, focused wallet, but ranks below rules that
carry more signal.
"""

from __future__ import annotations

from datetime import datetime

import duckdb
from pydantic import Field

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


class FreshWalletConfig(RuleConfig):
    max_wallet_age_days: float
    max_markets_traded: int
    min_position_usdc: float
    min_size_vs_median: float
    saturate_size_vs_median: float
    min_market_trades: int
    require_complete_history: bool = True
    history_start_month: str = "2022-11"
    # Only markets whose whole trade flow is loaded (the median trade size
    # needs all of it).
    require_complete_market: bool = True
    # Multiplies the rule's score (0, 1]; lower it to rank these alerts below other rules'.
    rule_weight: float = Field(default=1.0, gt=0, le=1)


def contiguous_months_until(con: duckdb.DuckDBPyConnection, start_month: str) -> datetime | None:
    """End of the gap-free run of backfilled months starting at `start_month`."""
    rows = con.execute(
        "SELECT key, end_ts FROM ingest_coverage WHERE scope = 'month' ORDER BY key"
    ).fetchall()
    covered = dict(rows)
    y, m = map(int, start_month.split("-"))
    until = None
    while (key := f"{y}-{m:02d}") in covered:
        until = covered[key]
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return until


class FreshWalletSingleMarket(Rule):
    rule_id = "fresh_wallet_single_market"
    config_model = FreshWalletConfig
    config: FreshWalletConfig

    def run(self, con: duckdb.DuckDBPyConnection, window: RunWindow) -> list[Alert]:
        c = self.config
        where, params = window_sql(window, "p.first_buy", "p.condition_id")
        months_until = contiguous_months_until(con, c.history_start_month)
        complete = build_complete_markets(con, c.history_start_month)
        rows = con.execute(
            f"""
            WITH market_stats AS (
                SELECT condition_id,
                       median(size * price) AS median_trade_usdc,
                       count(*)             AS n_market_trades
                FROM trades
                WHERE coalesce(role, 'taker') = 'taker' AND condition_id IS NOT NULL
                GROUP BY 1
            ),
            wallet_stats AS (
                SELECT wallet, min(timestamp) AS first_seen,
                       count(DISTINCT condition_id) AS markets_traded
                FROM trades GROUP BY 1
            ),
            pos AS (
                SELECT wallet, condition_id, token_id,
                       any_value(outcome) AS outcome,
                       min(timestamp) AS first_buy, max(timestamp) AS last_buy,
                       sum(size * price) AS notional, sum(size) AS shares,
                       list(trade_id) AS trade_ids
                FROM trades
                WHERE side = 'BUY' AND condition_id IS NOT NULL
                GROUP BY wallet, condition_id, token_id
            ),
            wallet_cov AS (
                SELECT key AS wallet, max(end_ts) AS end_ts
                FROM ingest_coverage WHERE scope = 'wallet' GROUP BY 1
            )
            SELECT p.wallet, p.condition_id, p.token_id, p.outcome, p.first_buy, p.last_buy,
                   p.notional, p.shares, p.trade_ids,
                   w.first_seen, w.markets_traded,
                   s.median_trade_usdc, s.n_market_trades,
                   mk.question, mk.slug, mk.winning_outcome, mk.token_ids, mk.winning_outcome_index,
                   (wc.end_ts IS NOT NULL AND wc.end_ts >= p.last_buy)
                     OR (CAST(? AS TIMESTAMP) IS NOT NULL AND p.last_buy < CAST(? AS TIMESTAMP))
                     AS history_complete,
                   CASE WHEN wc.end_ts IS NOT NULL AND wc.end_ts >= p.last_buy THEN 'data_api wallet history'
                        WHEN CAST(? AS TIMESTAMP) IS NOT NULL AND p.last_buy < CAST(? AS TIMESTAMP)
                        THEN 'backfill months from ' || ? END AS history_basis
            FROM pos p
            JOIN wallet_stats w USING (wallet)
            JOIN market_stats s USING (condition_id)
            LEFT JOIN markets mk USING (condition_id)
            LEFT JOIN wallet_cov wc USING (wallet)
            WHERE date_diff('second', w.first_seen, p.first_buy) <= ? * 86400
              AND w.markets_traded <= ?
              AND p.notional >= ?
              AND s.n_market_trades >= ?
              AND s.median_trade_usdc > 0
              AND p.notional >= ? * s.median_trade_usdc
              AND (NOT ? OR p.condition_id IN (SELECT condition_id FROM {complete}))
              {where}
            ORDER BY p.condition_id, p.wallet, p.token_id
            """,
            [
                months_until, months_until, months_until, months_until, c.history_start_month,
                c.max_wallet_age_days, c.max_markets_traded, c.min_position_usdc,
                c.min_market_trades, c.min_size_vs_median, c.require_complete_market, *params,
            ],
        )  # fmt: skip
        cols = [d[0] for d in rows.description]
        alerts = []
        for r in (dict(zip(cols, row, strict=True)) for row in rows.fetchall()):
            if c.require_complete_history and not r["history_complete"]:
                continue
            alerts.append(self._alert(con, r))
        return alerts

    def history_candidates(self, con: duckdb.DuckDBPyConnection, condition_id: str) -> list[str]:
        """Wallets in a market whose full history is worth loading for this rule.

        Uses only what is stored, which can make a wallet look newer and more
        focused than it is, never older or busier: stored first_seen is no
        earlier than the true one and stored markets_traded no higher. So every
        wallet this rule could flag once its history is loaded is in this list;
        the rest can be skipped. Wallets whose history is already complete are left out.
        """
        c = self.config
        rows = con.execute(
            """
            WITH ms AS (
                SELECT median(size * price) AS med, count(*) AS n FROM trades
                WHERE condition_id = ? AND coalesce(role, 'taker') = 'taker'
            ),
            pos AS (
                SELECT wallet, token_id, min(timestamp) AS first_buy, sum(size * price) AS usd
                FROM trades WHERE condition_id = ? AND side = 'BUY' GROUP BY 1, 2
            ),
            ws AS (
                SELECT wallet, min(timestamp) AS first_seen, count(DISTINCT condition_id) AS mk
                FROM trades WHERE wallet IN (SELECT wallet FROM pos) GROUP BY 1
            )
            SELECT DISTINCT p.wallet
            FROM pos p CROSS JOIN ms JOIN ws USING (wallet)
            WHERE ms.n >= ? AND ms.med > 0
              AND p.usd >= ? AND p.usd >= ? * ms.med
              AND date_diff('second', ws.first_seen, p.first_buy) <= ? * 86400
              AND ws.mk <= ?
              AND p.wallet NOT IN (SELECT key FROM ingest_coverage WHERE scope = 'wallet')
            ORDER BY 1
            """,
            [condition_id.lower(), condition_id.lower(), c.min_market_trades, c.min_position_usdc,
             c.min_size_vs_median, c.max_wallet_age_days, c.max_markets_traded],
        ).fetchall()  # fmt: skip
        return [r[0] for r in rows]

    def _alert(self, con: duckdb.DuckDBPyConnection, r: dict) -> Alert:
        c = self.config
        age_days = (r["first_buy"] - r["first_seen"]).total_seconds() / 86400
        ratio = r["notional"] / r["median_trade_usdc"]
        factors = {
            "size": round(log_scale(ratio, c.min_size_vs_median, c.saturate_size_vs_median), 4),
            "freshness": round(linear_down(age_days, c.max_wallet_age_days), 4),
            "focus": round(linear_down(r["markets_traded"] - 1, c.max_markets_traded), 4),
        }
        score = c.rule_weight * sum(factors.values()) / len(factors)
        won = None
        if r["winning_outcome_index"] is not None and r["token_ids"]:
            won = r["token_id"] == r["token_ids"][r["winning_outcome_index"]]
        avg_price = r["notional"] / r["shares"] if r["shares"] else None
        summary = (
            f"Wallet first seen {age_days:.1f} days before entering, active in "
            f"{r['markets_traded']} market(s), bought {r['notional']:,.0f} USDC of "
            f"'{r['outcome'] or r['token_id']}' ({ratio:,.0f}x the market's median trade)."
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
                    "outcome": r["outcome"],
                    "token_id": r["token_id"],
                    "wallet_first_seen": r["first_seen"],
                    "first_buy": r["first_buy"],
                    "wallet_age_at_entry_days": round(age_days, 3),
                    "markets_traded": r["markets_traded"],
                    "position_usdc": round(r["notional"], 2),
                    "position_shares": round(r["shares"], 4),
                    "avg_entry_price": round(avg_price, 4) if avg_price else None,
                    "market_median_trade_usdc": round(r["median_trade_usdc"], 2),
                    "market_taker_trades": r["n_market_trades"],
                    "size_vs_median": round(ratio, 1),
                    "history_complete": r["history_complete"],
                    "history_basis": r["history_basis"],
                    "position_won": won,
                },
                "score_factors": factors,
                "rule_weight": c.rule_weight,
                "trades": trades_evidence(con, r["trade_ids"]),
            },
        )
