"""DuckDB schema and write helpers. All timestamps are naive UTC."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

import duckdb

from oddly.models import Alert, Market, Trade

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    condition_id          VARCHAR PRIMARY KEY,
    gamma_id              VARCHAR,
    question              VARCHAR,
    slug                  VARCHAR,
    category              VARCHAR,
    event_slug            VARCHAR,
    outcomes              VARCHAR[],
    token_ids             VARCHAR[],
    created_at            TIMESTAMP,
    end_date              TIMESTAMP,
    closed                BOOLEAN,
    resolved_at           TIMESTAMP,
    winning_outcome       VARCHAR,
    winning_outcome_index INTEGER
);

-- One wallet's side of one fill (Data API) or of one OrderFilled event (backfill).
CREATE TABLE IF NOT EXISTS trades (
    trade_id      VARCHAR PRIMARY KEY,
    source        VARCHAR NOT NULL,
    tx_hash       VARCHAR NOT NULL,
    condition_id  VARCHAR,
    token_id      VARCHAR NOT NULL,
    wallet        VARCHAR NOT NULL,
    side          VARCHAR NOT NULL,
    outcome       VARCHAR,
    outcome_index INTEGER,
    price         DOUBLE NOT NULL,
    size          DOUBLE NOT NULL,
    timestamp     TIMESTAMP NOT NULL,
    role          VARCHAR
);
CREATE INDEX IF NOT EXISTS trades_condition ON trades (condition_id);
CREATE INDEX IF NOT EXISTS trades_wallet ON trades (wallet);

CREATE TABLE IF NOT EXISTS alerts (
    alert_id     VARCHAR PRIMARY KEY,
    rule_id      VARCHAR NOT NULL,
    rule_version VARCHAR NOT NULL,
    market_id    VARCHAR NOT NULL,
    wallets      VARCHAR[] NOT NULL,
    trade_ids    VARCHAR[] NOT NULL,
    score        DOUBLE NOT NULL,
    evidence     JSON NOT NULL,
    created_at   TIMESTAMP NOT NULL
);

-- What is known to be loaded completely. Rules that need a wallet's full history
-- (e.g. "first trade is recent") use this instead of trusting whatever is stored.
--   scope 'wallet', key = address: full history from the Data API (start=1)
--   scope 'month',  key = 'YYYY-MM': every fill of that month from the backfill
CREATE TABLE IF NOT EXISTS ingest_coverage (
    scope     VARCHAR NOT NULL,
    key       VARCHAR NOT NULL,
    source    VARCHAR NOT NULL,
    start_ts  TIMESTAMP NOT NULL,
    end_ts    TIMESTAMP NOT NULL,
    loaded_at TIMESTAMP NOT NULL,
    PRIMARY KEY (scope, key, source)
);

-- One row per rule run: the exact config used, so every alert can be re-derived.
CREATE TABLE IF NOT EXISTS rule_runs (
    run_id       VARCHAR PRIMARY KEY,
    started_at   TIMESTAMP NOT NULL,
    config_hash  VARCHAR NOT NULL,
    config_yaml  VARCHAR NOT NULL,
    params       JSON NOT NULL,
    n_trades     BIGINT NOT NULL,
    n_alerts     BIGINT NOT NULL
);

-- Open-market watch list (oddly watch). An entry is written once, the first time a
-- position qualifies, and never updated: its outcome is joined from markets after
-- the market resolves, so the track record cannot be edited after the fact.
CREATE TABLE IF NOT EXISTS watch_entries (
    entry_id      VARCHAR PRIMARY KEY,
    wallet        VARCHAR NOT NULL,
    condition_id  VARCHAR NOT NULL,
    token_id      VARCHAR NOT NULL,
    outcome       VARCHAR,
    first_seen    TIMESTAMP NOT NULL,
    first_buy     TIMESTAMP NOT NULL,
    last_buy      TIMESTAMP NOT NULL,
    usdc          DOUBLE NOT NULL,
    shares        DOUBLE NOT NULL,
    avg_price     DOUBLE NOT NULL,
    n_trades      INTEGER NOT NULL,
    tx_hashes     VARCHAR[] NOT NULL,
    market_end    TIMESTAMP,
    watch_version VARCHAR NOT NULL,
    config_hash   VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS watch_runs (
    run_at       TIMESTAMP PRIMARY KEY,
    config_hash  VARCHAR NOT NULL,
    config_yaml  VARCHAR NOT NULL,
    stats        JSON NOT NULL
);

-- Derived. realized_pnl is left NULL in v1: it needs positions and redemptions,
-- which are not ingested yet. first_seen is only as complete as the trades loaded
-- for that wallet (load its full history with `oddly ingest-wallet`).
CREATE OR REPLACE VIEW wallets AS
SELECT
    wallet,
    min(timestamp)               AS first_seen,
    max(timestamp)               AS last_seen,
    count(DISTINCT condition_id) AS markets_traded,
    count(*)                     AS n_trades,
    sum(size * price)            AS total_volume_usdc,
    CAST(NULL AS DOUBLE)         AS realized_pnl_usdc
FROM trades
GROUP BY wallet;
"""

TRADE_COLUMNS = [
    "trade_id", "source", "tx_hash", "condition_id", "token_id", "wallet", "side",
    "outcome", "outcome_index", "price", "size", "timestamp", "role",
]  # fmt: skip

MARKET_COLUMNS = list(Market.model_fields)


def connect(path: Path | str = ":memory:") -> duckdb.DuckDBPyConnection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path))
    con.execute(SCHEMA)
    return con


def upsert_markets(con: duckdb.DuckDBPyConnection, markets: Iterable[Market]) -> int:
    rows = [tuple(m.model_dump()[c] for c in MARKET_COLUMNS) for m in markets]
    if not rows:
        return 0
    cols = ", ".join(MARKET_COLUMNS)
    marks = ", ".join("?" for _ in MARKET_COLUMNS)
    con.executemany(f"INSERT OR REPLACE INTO markets ({cols}) VALUES ({marks})", rows)
    return len(rows)


def insert_trades(con: duckdb.DuckDBPyConnection, trades: Iterable[Trade]) -> int:
    """Insert trades, ignoring ones already stored. Returns rows offered."""
    rows = []
    for t in trades:
        d = t.model_dump()
        d["source"] = t.source.value
        d["side"] = t.side.value
        rows.append(tuple(d[c] for c in TRADE_COLUMNS))
    if not rows:
        return 0
    cols = ", ".join(TRADE_COLUMNS)
    marks = ", ".join("?" for _ in TRADE_COLUMNS)
    con.executemany(f"INSERT OR IGNORE INTO trades ({cols}) VALUES ({marks})", rows)
    return len(rows)


def record_coverage(
    con: duckdb.DuckDBPyConnection, scope: str, key: str, source: str, start_ts, end_ts
) -> None:
    con.execute(
        "INSERT OR REPLACE INTO ingest_coverage VALUES (?, ?, ?, ?, ?, now()::TIMESTAMP)",
        [scope, key, source, start_ts, end_ts],
    )


def insert_alerts(con: duckdb.DuckDBPyConnection, alerts: Iterable[Alert]) -> int:
    rows = [
        (a.alert_id, a.rule_id, a.rule_version, a.market_id, a.wallets, a.trade_ids,
         a.score, json.dumps(a.evidence, default=str), a.created_at)
        for a in alerts
    ]  # fmt: skip
    if not rows:
        return 0
    con.executemany("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    return len(rows)
