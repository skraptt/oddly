# Oddly (Polymarket Anomaly Detector)

Open-source tool that scans public Polymarket trading data and flags trades that look like they were made with prior knowledge of an event's outcome. Every alert must explain itself: which rule fired, which thresholds, which trades.

This is a standalone project. Do not couple it to any other repo.

## Principles

- **Explainable first.** v1 is rule-based only. No ML until the rules and backtests are solid.
- **"Anomaly", never "insider".** UI, README, alert text and code naming use neutral language ("anomaly", "flagged activity", "requires review"). The tool never claims wrongdoing.
- **No de-anonymisation.** Do not try to link wallets to real people (no ENS/social lookups, no off-chain enrichment). Wallets stay pseudonymous addresses.
- **Reproducible.** Every alert can be re-derived from stored raw data plus the rule config that produced it.

## Data sources

- **Polymarket Data API (v2)**: trades (per wallet / market / event / global), activity, positions, holders, open interest.
  - OpenAPI spec: https://data-api.polymarket.com/v2/openapi.json. Read it before writing the client; do not guess parameters.
- **Polymarket Gamma API**: market and event metadata (question, category, start/end dates, resolution, outcome).
- **Historical backfill for backtests**: the public Hugging Face dataset of all Polymarket CLOB fills (2020 to April 2026, CC-BY-4.0). Find the exact dataset and document its source and licence in the README.
- Respect rate limits. Cache raw responses and never re-fetch data you already have.

## Stack (suggested, can change if there is a good reason)

- Python 3.12, `uv` for env/deps
- `httpx` for the API client, `duckdb` for storage and analytics (handles the large backfill well)
- `pydantic` for models and rule configs, `pytest` for tests
- UI: start with a simple Streamlit or FastAPI + HTMX app; keep it thin

## Proposed layout

```
src/oddly/
  ingest/        # API clients, backfill loader, raw -> normalized tables
  models/        # Market, Trade, Wallet, Alert schemas
  rules/         # one file per rule, common Rule interface
  scoring/       # market outcome-risk score, alert scoring
  backtest/      # run rules over historical data, report results
  ui/            # dashboard
config/rules.yaml  # all thresholds live here, not in code
tests/
docs/methodology.md
```

## Core data model

- **markets**: id/condition_id, question, category, created_at, end_date, resolved_at, winning_outcome
- **trades**: tx_hash, market_id, wallet, side, outcome, price, size, timestamp
- **wallets** (derived): first_seen, markets_traded, total_volume, realized_pnl
- **alerts**: id, rule_id, rule_version, market_id, wallets[], trade_ids[], score, evidence (JSON), created_at

## Detection rules (v1)

All thresholds go in `config/rules.yaml`. Each rule returns evidence that is easy for a human to read.

1. **Fresh wallet, single market**: wallet's first trade is recent (e.g. < N days before the trade), it trades only one or very few markets, and the position size is large relative to that market's typical trade size.
2. **Pre-resolution concentration**: large buys on the low-probability side (e.g. price < 0.20) within the last X hours before resolution or the deciding announcement, where that side then wins.
3. **Improbable accuracy**: a wallet repeatedly wins long-shot positions across several markets. Flag outliers versus the expected win rate implied by entry prices.
4. **Coordinated wallets**: wallets with a shared funding source or near-simultaneous entries into the same market and side.

## Market outcome-risk score

Each market gets a score for how plausible it is that a small group knows or controls the outcome:
- Higher: corporate decisions, appointments, awards, announcements, anything decided by a few people
- Lower: sports scores, weather, broad macro data
- v1: keyword/category heuristics in config, documented and easy to override per market

Final alert score = trade anomaly score × market outcome-risk score.

## Milestones

1. Ingestion: API client + DuckDB schema + backfill loader, with tests on small fixtures
2. Rules 1 and 2 + backtest runner; produce a report of top flagged markets/wallets
3. Rules 3 and 4 + market risk score
4. Dashboard: alert list, alert detail (rule, thresholds, trades, price chart around the trades), market view
5. README, methodology doc, licence, first public release

## Working conventions

- Small commits, tests for every rule (synthetic fixtures with known-positive and known-negative cases)
- Do not commit API keys or large data files; data dir is gitignored
- Ask before adding heavy dependencies or changing the stack
