"""API -> raw cache -> normalized tables."""

from __future__ import annotations

from collections import Counter

import duckdb

from pmad import db
from pmad.ingest.data_api import DataApiClient
from pmad.ingest.gamma import GammaClient
from pmad.ingest.normalize import (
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
    """Taker-side trades of one market (the API's default, each fill once)."""
    return _insert(con, data_api.iter_trades(condition=condition_id, refresh=refresh))


def ingest_wallet_trades(
    con: duckdb.DuckDBPyConnection,
    data_api: DataApiClient,
    wallet: str,
    *,
    refresh: bool = False,
) -> tuple[int, int]:
    """A wallet's full taker-side trade history (`start=1`), for first_seen and breadth."""
    return _insert(con, data_api.iter_trades(user=wallet, start=1, refresh=refresh))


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
