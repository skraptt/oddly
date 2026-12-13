"""API -> raw cache -> normalized tables."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

import duckdb

from oddly import db
from oddly.ingest.data_api import DataApiClient, Truncated
from oddly.ingest.gamma import GammaClient
from oddly.ingest.normalize import (
    data_api_fill_key,
    market_from_gamma,
    resolved_at_from_resolution,
    trade_from_data_api,
)


def ingest_markets(
    con: duckdb.DuckDBPyConnection,
    gamma: GammaClient,
    data_api: DataApiClient,
    condition_ids: list[str],
    *,
    refresh: bool = False,
) -> int:
    """Fetch metadata (Gamma) and resolution time (Data API) for markets and upsert them."""
    rows = gamma.markets_by_condition(condition_ids, refresh=refresh)
    found = [r["conditionId"] for r in rows if r.get("conditionId")]
    resolved_at = {
        (r.get("condition_id") or "").lower(): resolved_at_from_resolution(r)
        for r in data_api.resolutions(found, refresh=refresh)
    }
    markets = [market_from_gamma(r, resolved_at.get(r["conditionId"].lower())) for r in rows]
    return db.upsert_markets(con, markets)


def ingest_market_trades(
    con: duckdb.DuckDBPyConnection,
    data_api: DataApiClient,
    condition_id: str,
    *,
    refresh: bool = False,
) -> tuple[int, int]:
    """Taker-side trades of one market (the API's default, each fill once).

    A finished walk is recorded in `ingest_coverage` (scope 'market'): rules
    that need a market's whole trade flow (its median trade, its price path)
    only use markets recorded as complete, not markets that only hold the
    trades of wallets whose histories were loaded.
    """
    started = datetime.now(UTC).replace(tzinfo=None)
    result = _insert(con, data_api.iter_trades(condition=condition_id, refresh=refresh))
    db.record_coverage(con, "market", condition_id.lower(), "data_api", datetime(1970, 1, 1), started)
    return result


def ingest_wallet_trades(
    con: duckdb.DuckDBPyConnection,
    data_api: DataApiClient,
    wallet: str,
    *,
    refresh: bool = False,
    max_pages: int | None = None,
) -> tuple[int, int, bool]:
    """A wallet's full taker-side trade history (`start=1`), for first_seen and breadth.

    Returns (offered, inserted, complete). Only a complete walk is recorded in
    `ingest_coverage`; a walk cut off by `max_pages` stores what it fetched but
    leaves the wallet's history marked incomplete.
    """
    rows: list[dict] = []
    complete = True
    try:
        for row in data_api.iter_trades(user=wallet, start=1, refresh=refresh, max_pages=max_pages):
            rows.append(row)
    except Truncated:
        complete = False
    offered, inserted = _insert(con, rows)
    if complete:
        db.record_coverage(
            con, "wallet", wallet.lower(), "data_api", datetime(1970, 1, 1),
            datetime.now(UTC).replace(tzinfo=None),
        )  # fmt: skip
    return offered, inserted, complete


def markets_missing_for_wallets(con: duckdb.DuckDBPyConnection, wallets: list[str]) -> list[str]:
    """Markets these wallets traded whose metadata is not stored."""
    rows = con.execute(
        """SELECT DISTINCT t.condition_id FROM trades t
           WHERE t.wallet IN (SELECT unnest(?)) AND t.condition_id IS NOT NULL
             AND t.condition_id NOT IN (SELECT condition_id FROM markets)
           ORDER BY 1""",
        [[w.lower() for w in wallets]],
    ).fetchall()
    return [r[0] for r in rows]


def wallets_with_large_positions(
    con: duckdb.DuckDBPyConnection, condition_id: str, min_usdc: float
) -> list[str]:
    """Wallets whose buys in a market add up to at least `min_usdc`."""
    rows = con.execute(
        """SELECT wallet FROM trades WHERE condition_id = ? AND side = 'BUY'
           GROUP BY wallet HAVING sum(size * price) >= ? ORDER BY wallet""",
        [condition_id.lower(), min_usdc],
    ).fetchall()
    return [r[0] for r in rows]


def _insert(con: duckdb.DuckDBPyConnection, rows) -> tuple[int, int]:
    before = con.execute("SELECT count(*) FROM trades").fetchone()[0]
    offered = 0
    batch = []
    seen: Counter[tuple] = Counter()
    for row in rows:
        key = data_api_fill_key(row)
        batch.append(trade_from_data_api(row, occurrence=seen[key]))
        seen[key] += 1
        if len(batch) >= 5000:
            offered += db.insert_trades(con, batch)
            batch.clear()
    offered += db.insert_trades(con, batch)
    after = con.execute("SELECT count(*) FROM trades").fetchone()[0]
    return offered, after - before
