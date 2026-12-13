# Polymarket Anomaly Detector (`pmad`)

An open-source tool that scans public Polymarket trading data and flags activity
that requires review: trading patterns that would be unusual if traders did not
already know an event's outcome. It is rule-based and explainable. Every alert
records which rule fired, with which thresholds, on which trades.

A flag is not a finding of wrongdoing. Plenty of flagged activity has an innocent
explanation (luck, public information read quickly, hedging elsewhere). Wallets
stay pseudonymous addresses: the tool does not try to link them to people.

**Status:** milestone 3 of 5. Ingestion, all four rules, the market
outcome-risk score and the backtest tools are in place. The dashboard is not
built yet. How the thresholds were chosen, and what the backtests found, is in
[`docs/methodology.md`](docs/methodology.md).

## Quick start

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest
```

```bash
# Market metadata (Gamma) + resolution time + all taker-side trades (Data API)
uv run pmad ingest-market 0x<condition_id>

# A wallet's full trade history (needed for "first seen" and breadth); with
# --with-markets also the metadata of every market it traded (rule 3 needs it)
uv run pmad ingest-wallet 0x<wallet> --with-markets

# Historical fills from the Envio dataset (whole months between the two dates)
uv run pmad backfill --from 2024-10-01 --to 2024-11-30
uv run pmad backfill --from 2024-10-01 --to 2024-11-30 --source /path/to/local/mirror
```

```bash
# Load a market plus the full history of every wallet that bought >= 1,000 USDC in it
# (rule 1 needs complete wallet histories; longer than --max-wallet-pages stays "incomplete")
uv run pmad ingest-market 0x<condition_id> --wallet-histories-min-usdc 1000

# Build a backtest set of "surprise" markets: resolved markets whose winner was
# still a long shot (< rule 2's max_entry_price) shortly before the outcome
# became known. One price-series request per market scanned.
uv run pmad find-surprises --end-from 2025-01-01 --end-to 2025-10-31 \
    --min-volume-shares 20000 --max-scan 1000 --save data/surprises.txt
uv run pmad ingest-market --from-file data/surprises.txt --wallet-histories-min-usdc 1000

# Run the enabled rules over stored data and write data/reports/<run_id>/report.md
uv run pmad backtest
uv run pmad backtest --from 2025-01-01 --to 2025-07-01 --only pre_resolution_concentration

# A surprise set alone flatters every late long shot. Add a seeded random sample
# of the scanned non-surprise markets as a control, load each set into its own
# database, then weight both to the scanned population. The report also
# compares winning with losing late long-shot positions (size, timing, share of
# the window's long-shot flow, wallet history).
uv run pmad find-surprises ... --save data/surprises.txt --save-controls data/controls.txt --seed 1
uv run pmad --db data/surprise.duckdb ingest-market --from-file data/surprises.txt --wallet-histories-for-rule1
uv run pmad --db data/control.duckdb ingest-market --from-file data/controls.txt --wallet-histories-for-rule1
uv run pmad compare-strata --stratum surprise data/surprise.duckdb 91/3000 \
    --stratum control data/control.duckdb 2909/3000 --out data/reports/strata
```

Data goes to `data/` (gitignored): `data/raw/` holds every raw API response,
gzipped with the request that produced it; `data/pmad.duckdb` holds the
normalized tables. Settings live in `config/sources.yaml`.

## Dashboard

```bash
uv run pmad serve            # http://127.0.0.1:8000, reads the configured database
uv run pmad --db data/surprise.duckdb serve --port 8765
```

A thin, read-only FastAPI + HTMX app (htmx is vendored; no external calls, no
JavaScript build). It shows the alert list (filter by run, rule, score,
market and wallet), each alert's detail (why it scored as it did, the market
risk reason, thresholds, every trade, and a price chart around the trades)
and a market view (price history, alerts, largest buyers).

## Rules

All thresholds live in [`config/rules.yaml`](config/rules.yaml); a copy of the
file is stored with every run (`rule_runs` table), and every alert's evidence
names the rule, its version, the thresholds, the measured values, the score
factors and each trade involved.

| Rule | Flags | Status |
|---|---|---|
| `fresh_wallet_single_market` | a wallet's first trade was days before a large position, it trades only one or two markets, and the position is many times the market's median trade | done |
| `pre_resolution_concentration` | large buys of a low-priced outcome shortly before the outcome became known, where that outcome won. "Became known" is read from the price (the start of the winner's final unbroken run at >= 0.90), because formal resolution often comes days later; it can be overridden per market. Wallets with late long-shot wins in other markets score higher | done |
| `improbable_accuracy` | a wallet whose long-shot positions won far more often than their prices imply (exact Poisson-binomial p-value; only wallets whose full history and markets are loaded) | done |
| `coordinated_wallets` | wallets that keep buying the same outcome within seconds of each other, in markets that are most of what they trade. Shared funding is not checked: it needs chain data the public APIs do not serve | done (entries only) |

Each rule scores 0 to 1 as a weighted mean of named factors (see each rule's
module docstring in `src/pmad/rules/`; weights in `rules.yaml`). The final
alert score is that times the market's **outcome-risk score**: high where a
few people know or decide the outcome (what a speaker says, appointments,
company announcements, awards), low where it is decided in public (games,
weather, prices, published statistics). The risk score is a keyword
heuristic in the `market_risk` section of `rules.yaml`; each alert records the
category and the text that matched, and any market can be overridden. The report compares flagged positions with a
baseline: positions bought at price *p* should win about *p* of the time, so a
rule whose flagged positions win far more often than their prices imply is
surfacing activity that requires review. There is no ground truth, so the report
makes no claim of precision.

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

The code is released under the [MIT licence](LICENSE).

- Data you download with it keeps its own terms: the historical backfill
  dataset is CC-BY-4.0 (see "Backfill dataset and licence" above), and the
  Polymarket APIs have their own terms of use.
- The dashboard vendors [htmx](https://htmx.org) 2.0.11
  (`src/pmad/ui/static/htmx.min.js`), licensed under the Zero-Clause BSD
  licence.
