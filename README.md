# Polymarket Anomaly Detector (`pmad`)

An open-source tool that scans public Polymarket trading data and flags activity
that requires review: trading patterns that would be unusual if traders did not
already know an event's outcome. It is rule-based and explainable. Every alert
records which rule fired, with which thresholds, on which trades.

A flag is not a finding of wrongdoing. Plenty of flagged activity has an innocent
explanation (luck, public information read quickly, hedging elsewhere). Wallets
stay pseudonymous addresses: the tool does not try to link them to people.

**Status:** milestone 1 of 5 (ingestion). The detection rules, backtests and
dashboard are not built yet.

## Quick start

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest
```

```bash
# Market metadata (Gamma) + resolution time + all taker-side trades (Data API)
uv run pmad ingest-market 0x<condition_id>

# A wallet's full trade history (needed for "first seen" and breadth)
uv run pmad ingest-wallet 0x<wallet>

# Historical fills from the Envio dataset (whole months between the two dates)
uv run pmad backfill --from 2024-10-01 --to 2024-11-30
uv run pmad backfill --from 2024-10-01 --to 2024-11-30 --source /path/to/local/mirror
```

Data goes to `data/` (gitignored): `data/raw/` holds every raw API response,
gzipped with the request that produced it; `data/pmad.duckdb` holds the
normalized tables. Settings live in `config/sources.yaml`.

## Data sources

| Source | Used for | Terms |
|---|---|---|
| [Polymarket Data API v2](https://data-api.polymarket.com/v2/openapi.json) | trades per market / wallet, resolution times | public, no key |
| [Polymarket Gamma API](https://gamma-api.polymarket.com/openapi.json) | market metadata, outcomes, final prices | public, no key |
| [Polymarket On-Chain: Complete v1 Dataset](https://huggingface.co/datasets/moose-code/polymarket-onchain-v1) (Hugging Face `moose-code/polymarket-onchain-v1`) | historical backfill for backtests | CC-BY-4.0 |

### Backfill dataset and licence

The historical backfill uses **"Polymarket On-Chain: Complete v1 Dataset"**,
indexed from Polygon by [Envio](https://envio.dev) with their open-source
[polymarket-indexer](https://github.com/enviodev/polymarket-indexer) and
published on Hugging Face at
<https://huggingface.co/datasets/moose-code/polymarket-onchain-v1>.

- Coverage: September 2020 to April 2026 (event logs up to block 85,948,287,
  2026-04-24 07:43:41 UTC, per the dataset's `SNAPSHOT.json`). CLOB fills start
  in November 2022; earlier activity is in the AMM (`fpmm_transaction`) tables,
  which `pmad` does not load.
- Size: about 1.17 billion `OrderFilled` events, 127 GB of monthly parquet files.
- Licence: [Creative Commons Attribution 4.0 (CC-BY-4.0)](https://creativecommons.org/licenses/by/4.0/),
  attribution to Envio (envio.dev). `pmad` does not redistribute the data; it
  reads it from the Hub or from your local copy.
- Not affiliated with or endorsed by Polymarket.

`pmad` reads these files: `order_filled/year=YYYY/month=MM.parquet`,
`position.parquet` (token → market and outcome index), `market_data.parquet`
(question, slug, outcome labels) and `condition.parquet` (on-chain payouts).
How fills become trade rows is documented in `src/pmad/ingest/backfill.py`.

Reading straight from `hf://` needs DuckDB's `httpfs` extension (downloaded from
`extensions.duckdb.org` on first use). For large backfills, mirror the files you
need locally and pass `--source`.

## Licence

To be chosen before the first public release (milestone 5).
