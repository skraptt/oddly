"""Load the Envio on-chain Polymarket dataset into the normalized tables.

Dataset: "Polymarket On-Chain: Complete v1 Dataset", indexed by Envio
(https://huggingface.co/datasets/moose-code/polymarket-onchain-v1), CC-BY-4.0.
Entities follow the open-source indexer (github.com/enviodev/polymarket-indexer,
schema.graphql):

- order_filled/year=YYYY/month=MM.parquet: one row per CTF Exchange `OrderFilled`
  log. id = "{block}_{logIndex}". Amounts are integers in 1e6 units; asset id "0"
  is the USDC (cash) leg.
- position.parquet: outcome token id -> (condition, outcomeIndex), binary conditions.
- market_data.parquet: token id -> condition, question, slug, outcomes (JSON
  string), endDate. Its outcomeIndex is never set by the indexer, so it is not used.
- condition.parquet: condition id -> payoutNumerators (set on resolution).

How a log becomes a trade row
-----------------------------
When a taker order matches N maker orders, the exchange emits N `OrderFilled`
logs (one per maker order: maker = the maker's wallet, taker = the taker's wallet)
and one aggregate log for the taker order (maker = the taker's wallet,
taker = the exchange contract). Each log is that `maker` wallet's view of the
fill, so every log gives exactly one row for `maker`:

- makerAssetId == "0": the wallet paid USDC, so it BUYs takerAssetId;
  size = takerAmount / 1e6, price = makerAmount / takerAmount.
- otherwise it SELLs makerAssetId; size = makerAmount / 1e6,
  price = takerAmount / makerAmount.
- role = 'taker' when `taker` is an exchange contract (aggregate log), else 'maker'.

Reading the taker's side from the aggregate log, and not by inverting maker
logs, is right for every match type, including complementary "mint" matches
where both sides buy. For market-wide volume, count `role = 'taker'` rows only:
maker rows describe the same fills from the other side.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

import duckdb

from oddly import db

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackfillResult:
    months: list[str]
    trades_offered: int
    trades_inserted: int
    markets_inserted: int


def month_range(start: date, end: date) -> list[tuple[int, int]]:
    """Inclusive list of (year, month) between two dates."""
    out = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _sql_list(values: list[str]) -> str:
    return "[" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + "]"


def _prepare_remote(con: duckdb.DuckDBPyConnection, source: str) -> None:
    if source.startswith(("hf://", "http://", "https://")):
        con.execute("INSTALL httpfs; LOAD httpfs;")


def load_reference_tables(
    con: duckdb.DuckDBPyConnection, source: str, condition_ids: list[str] | None = None
) -> None:
    """Stage token -> market mapping and resolved payouts as temp tables."""
    _prepare_remote(con, source)
    src = source.rstrip("/")

    def cond_filter(column: str) -> str:
        if not condition_ids:
            return ""
        ids = _sql_list([c.lower() for c in condition_ids])
        return f"WHERE lower({column}) IN (SELECT unnest({ids}))"

    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE bf_tokens AS
        SELECT CAST(id AS VARCHAR) AS token_id,
               lower(condition)    AS condition_id,
               CAST(outcomeIndex AS INTEGER) AS outcome_index
        FROM read_parquet('{src}/position.parquet')
        {cond_filter("condition")}
    """)
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE bf_market_data AS
        SELECT lower(condition) AS condition_id,
               any_value(marketName) AS question,
               any_value(marketSlug) AS slug,
               any_value(outcomes)   AS outcomes_json,
               any_value(endDate)    AS end_date_raw
        FROM read_parquet('{src}/market_data.parquet')
        {cond_filter("condition")}
        GROUP BY 1
    """)
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE bf_conditions AS
        SELECT lower(id) AS condition_id,
               CAST(payoutNumerators AS VARCHAR[]) AS payouts
        FROM read_parquet('{src}/condition.parquet')
        {cond_filter("id")}
    """)


def load_markets(con: duckdb.DuckDBPyConnection) -> int:
    """Insert markets known to the backfill that are not stored yet.

    Existing rows (for example ones enriched from Gamma) are kept; only a
    missing winning outcome is filled in from on-chain payouts. `resolved_at`
    is not in the dataset; enrich from the APIs for that.
    """
    before = con.execute("SELECT count(*) FROM markets").fetchone()[0]
    con.execute("""
        CREATE OR REPLACE TEMP TABLE bf_markets AS
        WITH toks AS (
            SELECT condition_id, list(token_id ORDER BY outcome_index) AS token_ids
            FROM bf_tokens GROUP BY 1
        ),
        win AS (
            -- winner only when exactly one outcome has a non-zero payout
            SELECT condition_id,
                   CASE WHEN len(list_filter(payouts, lambda x: CAST(x AS HUGEINT) > 0)) = 1
                        THEN list_position(list_transform(payouts, lambda x: CAST(x AS HUGEINT) > 0), true) - 1
                   END AS winning_outcome_index
            FROM bf_conditions WHERE len(payouts) > 0
        )
        SELECT t.condition_id,
               md.question, md.slug,
               TRY_CAST(md.outcomes_json AS VARCHAR[]) AS outcomes,
               t.token_ids,
               CAST(TRY_CAST(md.end_date_raw AS TIMESTAMPTZ) AT TIME ZONE 'UTC' AS TIMESTAMP) AS end_date,
               w.winning_outcome_index
        FROM toks t
        LEFT JOIN bf_market_data md USING (condition_id)
        LEFT JOIN win w USING (condition_id)
    """)
    con.execute("""
        INSERT OR IGNORE INTO markets
            (condition_id, question, slug, outcomes, token_ids, end_date,
             winning_outcome_index, winning_outcome)
        SELECT condition_id, question, slug, outcomes, token_ids, end_date,
               winning_outcome_index,
               CASE WHEN winning_outcome_index IS NOT NULL THEN outcomes[winning_outcome_index + 1] END
        FROM bf_markets
    """)
    con.execute("""
        UPDATE markets SET
            winning_outcome_index = b.winning_outcome_index,
            winning_outcome = coalesce(markets.outcomes, b.outcomes)[b.winning_outcome_index + 1]
        FROM bf_markets b
        WHERE markets.condition_id = b.condition_id
          AND markets.winning_outcome_index IS NULL
          AND b.winning_outcome_index IS NOT NULL
    """)
    return con.execute("SELECT count(*) FROM markets").fetchone()[0] - before


def load_trades(
    con: duckdb.DuckDBPyConnection,
    source: str,
    months: list[tuple[int, int]],
    exchange_addresses: list[str],
    *,
    usdc_decimals: int = 6,
    restrict_to_staged_tokens: bool = False,
) -> tuple[int, int]:
    """Insert trade rows for the given months. Returns (offered, inserted)."""
    _prepare_remote(con, source)
    src = source.rstrip("/")
    files = [f"{src}/order_filled/year={y}/month={m:02d}.parquet" for y, m in months]
    scale = 10**usdc_decimals
    exch = _sql_list([a.lower() for a in exchange_addresses])
    token_join = "JOIN" if restrict_to_staged_tokens else "LEFT JOIN"

    before = con.execute("SELECT count(*) FROM trades").fetchone()[0]
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE bf_trades AS
        WITH f AS (
            SELECT CAST(id AS VARCHAR)                     AS event_id,
                   lower(transactionHash)                  AS tx_hash,
                   CAST(timestamp AS BIGINT)               AS ts,
                   lower(maker)                            AS wallet,
                   lower(taker)                            AS taker,
                   CAST(makerAssetId AS VARCHAR)           AS maker_asset,
                   CAST(takerAssetId AS VARCHAR)           AS taker_asset,
                   CAST(makerAmountFilled AS HUGEINT)      AS maker_amt,
                   CAST(takerAmountFilled AS HUGEINT)      AS taker_amt
            FROM read_parquet({_sql_list(files)})
        ),
        sided AS (
            SELECT *,
                   CASE WHEN maker_asset = '0' THEN 'BUY' ELSE 'SELL' END AS side,
                   CASE WHEN maker_asset = '0' THEN taker_asset ELSE maker_asset END AS token_id,
                   CASE WHEN maker_asset = '0' THEN taker_amt ELSE maker_amt END AS token_amt,
                   CASE WHEN maker_asset = '0' THEN maker_amt ELSE taker_amt END AS usdc_amt
            FROM f
            WHERE maker_amt > 0 AND taker_amt > 0
              AND (maker_asset = '0') <> (taker_asset = '0')   -- exactly one cash leg
        )
        SELECT 'envio:' || s.event_id                       AS trade_id,
               'envio_backfill'                             AS source,
               s.tx_hash,
               t.condition_id,
               s.token_id,
               s.wallet,
               s.side,
               CASE WHEN t.outcome_index IS NOT NULL THEN md_outcome.label END AS outcome,
               t.outcome_index,
               CAST(s.usdc_amt AS DOUBLE) / CAST(s.token_amt AS DOUBLE) AS price,
               CAST(s.token_amt AS DOUBLE) / {scale}         AS size,
               make_timestamp(s.ts * 1000000)               AS timestamp,
               CASE WHEN s.taker IN (SELECT unnest({exch})) THEN 'taker' ELSE 'maker' END AS role
        FROM sided s
        {token_join} bf_tokens t ON t.token_id = s.token_id
        LEFT JOIN LATERAL (
            SELECT TRY_CAST(md.outcomes_json AS VARCHAR[])[t.outcome_index + 1] AS label
            FROM bf_market_data md WHERE md.condition_id = t.condition_id
        ) md_outcome ON true
    """)
    offered = con.execute("SELECT count(*) FROM bf_trades").fetchone()[0]
    bad = con.execute("SELECT count(*) FROM bf_trades WHERE price > 1 OR price < 0").fetchone()[0]
    if bad:
        log.warning("dropping %d backfill rows with a price outside [0, 1]", bad)
    con.execute("INSERT OR IGNORE INTO trades SELECT * FROM bf_trades WHERE price BETWEEN 0 AND 1")
    inserted = con.execute("SELECT count(*) FROM trades").fetchone()[0] - before
    return offered, inserted


def run_backfill(
    con: duckdb.DuckDBPyConnection,
    source: str,
    start: date,
    end: date,
    exchange_addresses: list[str],
    *,
    condition_ids: list[str] | None = None,
    usdc_decimals: int = 6,
) -> BackfillResult:
    months = month_range(start, end)
    load_reference_tables(con, source, condition_ids)
    markets_inserted = load_markets(con)
    offered, inserted = load_trades(
        con, source, months, exchange_addresses,
        usdc_decimals=usdc_decimals, restrict_to_staged_tokens=bool(condition_ids),
    )  # fmt: skip
    if not condition_ids:  # a market-filtered load does not cover the whole month
        for y, m in months:
            nxt = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
            db.record_coverage(
                con, "month", f"{y}-{m:02d}", "envio_backfill",
                datetime(y, m, 1), datetime.combine(nxt, datetime.min.time()),
            )  # fmt: skip
    return BackfillResult(
        months=[f"{y}-{m:02d}" for y, m in months],
        trades_offered=offered,
        trades_inserted=inserted,
        markets_inserted=markets_inserted,
    )
