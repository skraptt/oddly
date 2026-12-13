"""Rule 3: improbable accuracy.

Flags a wallet whose long-shot positions won far more often than their entry
prices implied.

A long-shot position is all of a wallet's buys of one outcome of one resolved
market, at an average price below `max_entry_price`, at least
`min_position_usdc`, and mostly held: shares sold back are at most
`1 - min_held_fraction` of the shares bought (a position sold before resolution
did not ride on the outcome).

Each position's entry price is the market's estimate of its chance to win. If
the wallet had no edge, its number of wins would follow a Poisson-binomial
distribution with those chances. The rule computes the exact probability of
at least the observed number of wins under that assumption (the p-value) and
flags wallets with

- at least `min_positions` long-shot positions and `min_wins` wins,
- wins / expected wins >= `min_lift`, and
- p-value <= `max_p_value`.

Many wallets are tested, so some will cross any threshold by luck alone; every
alert reports how many wallets were tested in the same run, and the p-value is
not corrected for that. A small p-value means "unusual enough to look at", not
"not luck".

Wins only count if the losses are loaded too. A database built around
surprising markets holds a wallet's wins there and few of its losses, so with
`require_complete_history` only wallets whose whole trade history is loaded
(as in rule 1) are tested, and only if none of their long-shot positions is in
a market whose metadata is missing (its outcome, win or loss, would be
unknown; `oddly ingest-wallet --with-markets` loads them). Positions in markets
that have not resolved yet are left out without penalty.

The alert is attached to the market of the wallet's most recent winning
long-shot position; the evidence lists every position, won and lost.

Score = weighted mean (weights in `score_weights`) of:
  significance  log-scaled -log10(p), 0 at max_p_value, 1 at saturate_p_value
  lift          log-scaled wins / expected, 0 at min_lift, 1 at saturate_lift
  size          log-scaled USDC in winning long shots, 0 at min_position_usdc
                times min_wins, 1 at saturate_won_usdc
"""

from __future__ import annotations

import math
from typing import Literal

import duckdb
from pydantic import Field, field_validator

from oddly.models import Alert
from oddly.rules.base import Rule, RuleConfig, RunWindow, log_scale, window_sql
from oddly.rules.fresh_wallet import contiguous_months_until

Factor = Literal["significance", "lift", "size"]


class ImprobableAccuracyConfig(RuleConfig):
    max_entry_price: float = Field(gt=0, lt=1)
    min_position_usdc: float
    min_held_fraction: float = Field(ge=0, le=1)
    min_positions: int = Field(ge=1)
    min_wins: int = Field(ge=1)
    min_lift: float
    saturate_lift: float
    max_p_value: float = Field(gt=0, lt=1)
    saturate_p_value: float = Field(gt=0, lt=1)
    saturate_won_usdc: float
    require_complete_history: bool = True
    history_start_month: str = "2022-11"
    score_weights: dict[Factor, float] = {"significance": 1.0, "lift": 1.0, "size": 1.0}

    @field_validator("score_weights")
    @classmethod
    def _positive_total(cls, w: dict[str, float]) -> dict[str, float]:
        if any(v < 0 for v in w.values()) or sum(w.values()) <= 0:
            raise ValueError("score_weights must be >= 0 and not all 0")
        return w


def tail_probability(probs: list[float], wins: int) -> float:
    """P(X >= wins) for X a sum of independent Bernoulli(p) (Poisson binomial).

    Exact, O(len(probs) * wins): states 0..wins-1 are tracked and everything at
    or above `wins` is absorbed into one state.
    """
    if wins <= 0:
        return 1.0
    if wins > len(probs):
        return 0.0
    dist = [1.0] + [0.0] * (wins - 1)  # P(X = k) for k < wins
    done = 0.0  # P(X >= wins)
    for p in probs:
        done += dist[-1] * p
        for k in range(wins - 1, 0, -1):
            dist[k] = dist[k] * (1 - p) + dist[k - 1] * p
        dist[0] *= 1 - p
    return min(1.0, max(0.0, done))


class ImprobableAccuracy(Rule):
    rule_id = "improbable_accuracy"
    config_model = ImprobableAccuracyConfig
    config: ImprobableAccuracyConfig

    def positions(self, con: duckdb.DuckDBPyConnection) -> list[dict]:
        """Every long-shot position in a resolved market, with history coverage."""
        c = self.config
        months_until = contiguous_months_until(con, c.history_start_month)
        rows = con.execute(
            """
            WITH t AS (
                SELECT t.*, m.token_ids[m.winning_outcome_index + 1] AS winning_token,
                       m.question, m.slug, m.resolved_at
                FROM trades t JOIN markets m USING (condition_id)
                WHERE m.winning_outcome_index IS NOT NULL AND t.token_id IS NOT NULL
            ),
            pos AS (
                SELECT wallet, condition_id, token_id,
                       any_value(token_id = winning_token) AS won,
                       any_value(outcome) FILTER (WHERE side = 'BUY') AS outcome,
                       any_value(question) AS question, any_value(slug) AS slug,
                       any_value(resolved_at) AS resolved_at,
                       sum(size * price) FILTER (WHERE side = 'BUY') AS usdc,
                       sum(size) FILTER (WHERE side = 'BUY') AS bought,
                       coalesce(sum(size) FILTER (WHERE side = 'SELL'), 0) AS sold,
                       min(timestamp) FILTER (WHERE side = 'BUY') AS first_buy,
                       max(timestamp) AS last_trade,
                       list(trade_id ORDER BY timestamp, trade_id) AS trade_ids
                FROM t GROUP BY wallet, condition_id, token_id
                HAVING sum(size) FILTER (WHERE side = 'BUY') > 0
            ),
            cov AS (
                SELECT key AS wallet, max(end_ts) AS end_ts
                FROM ingest_coverage WHERE scope = 'wallet' GROUP BY 1
            )
            SELECT p.*, p.usdc / p.bought AS avg_price, 1 - p.sold / p.bought AS held_fraction,
                   cov.end_ts AS history_end
            FROM pos p LEFT JOIN cov USING (wallet)
            WHERE p.usdc >= ? AND p.usdc / p.bought < ? AND 1 - p.sold / p.bought >= ?
            ORDER BY p.wallet, p.first_buy, p.condition_id, p.token_id
            """,
            [c.min_position_usdc, c.max_entry_price, c.min_held_fraction],
        )
        cols = [d[0] for d in rows.description]
        out = []
        for r in rows.fetchall():
            d = dict(zip(cols, r, strict=True))
            d["history_complete"] = (d["history_end"] is not None and d["history_end"] >= d["last_trade"]) or (
                months_until is not None and d["last_trade"] < months_until
            )
            out.append(d)
        return out

    def unknown_market_positions(self, con: duckdb.DuckDBPyConnection) -> dict[str, int]:
        """Per wallet: long-shot-priced, held buy positions in markets with no metadata."""
        c = self.config
        rows = con.execute(
            """
            SELECT wallet, count(*) FROM (
                SELECT wallet, condition_id, token_id
                FROM trades
                WHERE condition_id IS NOT NULL AND condition_id NOT IN (SELECT condition_id FROM markets)
                GROUP BY ALL
                HAVING sum(size) FILTER (WHERE side = 'BUY') > 0
                   AND sum(size * price) FILTER (WHERE side = 'BUY') >= ?
                   AND sum(size * price) FILTER (WHERE side = 'BUY') / sum(size) FILTER (WHERE side = 'BUY') < ?
                   AND 1 - coalesce(sum(size) FILTER (WHERE side = 'SELL'), 0)
                         / sum(size) FILTER (WHERE side = 'BUY') >= ?
            ) GROUP BY 1
            """,
            [c.min_position_usdc, c.max_entry_price, c.min_held_fraction],
        )
        return dict(rows.fetchall())

    def run(self, con: duckdb.DuckDBPyConnection, window: RunWindow) -> list[Alert]:
        c = self.config
        unknown = self.unknown_market_positions(con)
        # A wallet is considered if one of its winning long shots was bought in the window.
        where, params = window_sql(window, "timestamp", "condition_id")
        in_window = set(
            con.execute(f"SELECT DISTINCT wallet, condition_id FROM trades WHERE side = 'BUY' {where}", params).fetchall()
        )
        by_wallet: dict[str, list[dict]] = {}
        for p in self.positions(con):
            by_wallet.setdefault(p["wallet"], []).append(p)

        tested = []
        for wallet, ps in sorted(by_wallet.items()):
            if c.require_complete_history and (
                not all(p["history_complete"] for p in ps) or unknown.get(wallet, 0) > 0
            ):
                continue
            if len(ps) < c.min_positions:
                continue
            tested.append((wallet, ps))

        alerts = []
        for wallet, ps in tested:
            wins = [p for p in ps if p["won"]]
            if len(wins) < c.min_wins or not any((wallet, p["condition_id"]) in in_window for p in wins):
                continue
            expected = sum(p["avg_price"] for p in ps)
            lift = len(wins) / expected if expected > 0 else math.inf
            if lift < c.min_lift:
                continue
            pval = tail_probability([p["avg_price"] for p in ps], len(wins))
            if pval > c.max_p_value:
                continue
            alerts.append(self._alert(wallet, ps, wins, expected, lift, pval, len(tested), unknown.get(wallet, 0)))
        return alerts

    def _alert(self, wallet, ps, wins, expected, lift, pval, n_tested, n_unknown) -> Alert:
        c = self.config
        won_usdc = sum(p["usdc"] for p in wins)
        neglog = -math.log10(max(pval, 1e-300))
        factors = {
            "significance": round(
                log_scale(neglog, -math.log10(c.max_p_value), -math.log10(c.saturate_p_value)), 4
            ),
            "lift": round(log_scale(lift, c.min_lift, c.saturate_lift), 4),
            "size": round(log_scale(won_usdc, c.min_position_usdc * c.min_wins, c.saturate_won_usdc), 4),
        }
        weights = {k: c.score_weights.get(k, 0.0) for k in factors}
        score = sum(factors[k] * weights[k] for k in factors) / sum(weights.values())
        latest = max(wins, key=lambda p: (p["last_trade"], p["condition_id"]))
        summary = (
            f"{len(wins)} of {len(ps)} long-shot positions (average entry below {c.max_entry_price:g}) won, "
            f"where the entry prices imply {expected:.1f} wins (lift {lift:.1f}). Chance of at least this "
            f"many wins if every price was a fair estimate: {pval:.2g}, before allowing for the "
            f"{n_tested} wallets tested."
        )
        positions = [
            {
                "condition_id": p["condition_id"], "question": p["question"], "slug": p["slug"],
                "outcome": p["outcome"], "won": p["won"], "avg_entry_price": round(p["avg_price"], 4),
                "position_usdc": round(p["usdc"], 2), "held_fraction": round(p["held_fraction"], 4),
                "first_buy": p["first_buy"], "resolved_at": p["resolved_at"],
            }  # fmt: skip
            for p in ps
        ]
        return self.make_alert(
            market_id=latest["condition_id"],
            wallets=[wallet],
            trade_ids=[t for p in ps for t in p["trade_ids"]],
            score=score,
            evidence={
                "summary": summary,
                "measured": {
                    "wallet": wallet,
                    "positions": len(ps),
                    "wins": len(wins),
                    "expected_wins": round(expected, 3),
                    "lift": round(lift, 3),
                    "p_value": pval,
                    "wallets_tested": n_tested,
                    "won_usdc": round(won_usdc, 2),
                    "positions_in_markets_without_metadata": n_unknown,
                    "attached_market": "most recent winning long-shot position",
                },
                "positions": positions,
                "score_factors": factors,
                "score_weights": weights,
            },
        )
