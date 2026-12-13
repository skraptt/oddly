"""Rule 4: coordinated wallets (near-simultaneous entries).

Flags a group of wallets that repeatedly enter the same markets together:
buys of the same outcome of the same market, within `max_gap_seconds` of each
other, in at least `min_shared_markets` different markets.

One shared burst means little: news makes many wallets buy at once. The same
wallets doing it again and again, in markets that make up much of what they
trade, is the pattern. So a pair of wallets qualifies when

- both buys are taker trades (with `taker_only`: the makers filled by one
  taker order trade at the same moment without choosing to) of at least
  `min_trade_usdc`, in different transactions;
- they co-enter in at least `min_shared_markets` distinct markets; and
- those shared markets are at least `min_overlap_share` of the markets the
  more active wallet of the two bought in, so both wallets trade mostly
  together (high-frequency wallets that are in every market meet everyone by
  chance).

Qualifying pairs are joined into groups (connected components); every pair in
a group is listed in the evidence. The alert is attached to the group's most
recent shared market.

Shared funding (wallets paid from the same source) is the other half of the
pattern in the brief. It needs Polygon chain data that the public Polymarket
APIs do not provide, so this version does not test it.

Score = weighted mean (weights in `score_weights`) of:
  repetition  log-scaled shared markets of the group's strongest pair,
              0 at min_shared_markets - 1, 1 at saturate_shared_markets
  overlap     the strongest pair's overlap share, rescaled from
              min_overlap_share (0) to 1 (1)
  tightness   1 - median gap between the paired buys / max_gap_seconds
  size        log-scaled USDC the group spent in its shared entries,
              0 at min_trade_usdc, 1 at saturate_group_usdc
"""

from __future__ import annotations

import statistics
from typing import Literal

import duckdb
from pydantic import Field, field_validator

from oddly.models import Alert
from oddly.rules.base import Rule, RuleConfig, RunWindow, linear_down, log_scale, window_sql

Factor = Literal["repetition", "overlap", "tightness", "size"]


class CoordinatedConfig(RuleConfig):
    max_gap_seconds: float = Field(gt=0)
    min_trade_usdc: float
    min_shared_markets: int = Field(ge=1)
    saturate_shared_markets: int
    min_overlap_share: float = Field(ge=0, le=1)
    saturate_group_usdc: float
    taker_only: bool = True
    score_weights: dict[Factor, float] = {"repetition": 1.0, "overlap": 1.0, "tightness": 1.0, "size": 1.0}

    @field_validator("score_weights")
    @classmethod
    def _positive_total(cls, w: dict[str, float]) -> dict[str, float]:
        if any(v < 0 for v in w.values()) or sum(w.values()) <= 0:
            raise ValueError("score_weights must be >= 0 and not all 0")
        return w


class CoordinatedWallets(Rule):
    rule_id = "coordinated_wallets"
    config_model = CoordinatedConfig
    config: CoordinatedConfig

    def co_entries(self, con: duckdb.DuckDBPyConnection) -> list[dict]:
        """Every pair of qualifying buys by two wallets close enough in time."""
        c = self.config
        role = "AND coalesce(role, 'taker') = 'taker'" if c.taker_only else ""
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE r4_buys AS
            SELECT trade_id, tx_hash, wallet, condition_id, token_id, timestamp, size * price AS usdc,
                   epoch(timestamp) AS ts
            FROM trades
            WHERE side = 'BUY' AND condition_id IS NOT NULL AND token_id IS NOT NULL
              AND size * price >= ? {role}
            """,
            [c.min_trade_usdc],
        )
        rows = con.execute(
            """
            SELECT a.wallet AS wallet_a, b.wallet AS wallet_b, a.condition_id, a.token_id,
                   a.trade_id AS trade_a, b.trade_id AS trade_b,
                   a.timestamp AS ts_a, b.timestamp AS ts_b,
                   abs(a.ts - b.ts) AS gap, a.usdc AS usdc_a, b.usdc AS usdc_b
            FROM r4_buys a JOIN r4_buys b
              ON a.condition_id = b.condition_id AND a.token_id = b.token_id
             AND a.wallet < b.wallet AND a.tx_hash IS DISTINCT FROM b.tx_hash
             AND b.ts >= a.ts - ? AND b.ts <= a.ts + ?
            ORDER BY wallet_a, wallet_b, a.condition_id, ts_a, trade_a, trade_b
            """,
            [c.max_gap_seconds, c.max_gap_seconds],
        )
        cols = [d[0] for d in rows.description]
        return [dict(zip(cols, r, strict=True)) for r in rows.fetchall()]

    def run(self, con: duckdb.DuckDBPyConnection, window: RunWindow) -> list[Alert]:
        c = self.config
        pairs: dict[tuple[str, str], list[dict]] = {}
        for e in self.co_entries(con):
            pairs.setdefault((e["wallet_a"], e["wallet_b"]), []).append(e)
        if not pairs:
            return []
        markets_bought = dict(
            con.execute("SELECT wallet, count(DISTINCT condition_id) FROM r4_buys GROUP BY 1").fetchall()
        )

        qualifying: dict[tuple[str, str], dict] = {}
        for (a, b), es in pairs.items():
            shared = sorted({e["condition_id"] for e in es})
            if len(shared) < c.min_shared_markets:
                continue
            overlap = len(shared) / max(markets_bought[a], markets_bought[b])
            if overlap < c.min_overlap_share:
                continue
            qualifying[(a, b)] = {"wallets": [a, b], "shared_markets": shared, "overlap": overlap, "entries": es}
        if not qualifying:
            return []

        # Groups: connected components of qualifying pairs.
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for a, b in qualifying:
            parent[find(a)] = find(b)
        groups: dict[str, list[tuple[str, str]]] = {}
        for pair in sorted(qualifying):
            groups.setdefault(find(pair[0]), []).append(pair)

        where, params = window_sql(window, "timestamp", "condition_id")
        in_window = set(
            con.execute(f"SELECT DISTINCT wallet, condition_id FROM trades WHERE side = 'BUY' {where}", params).fetchall()
        )
        alerts = []
        for group_pairs in groups.values():
            ps = [qualifying[p] for p in group_pairs]
            entries = [e for p in ps for e in p["entries"] if e["condition_id"] in set(p["shared_markets"])]
            if not any((e["wallet_a"], e["condition_id"]) in in_window for e in entries):
                continue
            alerts.append(self._alert(con, ps, entries))
        return alerts

    def _alert(self, con: duckdb.DuckDBPyConnection, ps: list[dict], entries: list[dict]) -> Alert:
        c = self.config
        wallets = sorted({w for p in ps for w in p["wallets"]})
        best = max(ps, key=lambda p: (len(p["shared_markets"]), p["overlap"], p["wallets"]))
        trade_usdc: dict[str, float] = {}
        for e in entries:
            trade_usdc[e["trade_a"]] = e["usdc_a"]
            trade_usdc[e["trade_b"]] = e["usdc_b"]
        group_usdc = sum(trade_usdc.values())
        median_gap = statistics.median(e["gap"] for e in entries)
        span = 1 - c.min_overlap_share
        factors = {
            "repetition": round(
                log_scale(len(best["shared_markets"]), max(c.min_shared_markets - 1, 0.5), c.saturate_shared_markets), 4
            ),
            "overlap": round((best["overlap"] - c.min_overlap_share) / span if span > 0 else 1.0, 4),
            "tightness": round(linear_down(median_gap, c.max_gap_seconds), 4),
            "size": round(log_scale(group_usdc, c.min_trade_usdc, c.saturate_group_usdc), 4),
        }
        weights = {k: c.score_weights.get(k, 0.0) for k in factors}
        score = sum(factors[k] * weights[k] for k in factors) / sum(weights.values())

        shared_all = sorted({m for p in ps for m in p["shared_markets"]})
        questions = dict(
            con.execute(
                "SELECT condition_id, question FROM markets WHERE condition_id IN (SELECT unnest(?))", [shared_all]
            ).fetchall()
        )
        latest = max(entries, key=lambda e: (max(e["ts_a"], e["ts_b"]), e["condition_id"]))
        summary = (
            f"{len(wallets)} wallets bought the same outcome within {c.max_gap_seconds:g}s of each other in "
            f"{len(shared_all)} market(s); the closest pair did so in {len(best['shared_markets'])} markets, "
            f"{best['overlap']:.0%} of the loaded markets the more active of the two bought in "
            f"(median gap {median_gap:.0f}s, {group_usdc:,.0f} USDC in these entries). "
            "Shared funding was not checked."
        )
        return self.make_alert(
            market_id=latest["condition_id"],
            wallets=wallets,
            trade_ids=sorted(trade_usdc),
            score=score,
            evidence={
                "summary": summary,
                "measured": {
                    "wallets": wallets,
                    "shared_markets": len(shared_all),
                    "median_gap_seconds": median_gap,
                    "group_usdc": round(group_usdc, 2),
                    "attached_market": "most recent shared entry",
                    "funding_checked": False,
                },
                "pairs": [
                    {
                        "wallets": p["wallets"],
                        "shared_markets": [
                            {"condition_id": m, "question": questions.get(m)} for m in p["shared_markets"]
                        ],
                        "overlap_share": round(p["overlap"], 4),
                    }
                    for p in ps
                ],
                "entries": [
                    {
                        "condition_id": e["condition_id"], "token_id": e["token_id"],
                        "wallet_a": e["wallet_a"], "trade_a": e["trade_a"], "time_a": e["ts_a"],
                        "wallet_b": e["wallet_b"], "trade_b": e["trade_b"], "time_b": e["ts_b"],
                        "gap_seconds": e["gap"],
                    }  # fmt: skip
                    for e in entries
                ],
                "score_factors": factors,
                "score_weights": weights,
            },
        )
