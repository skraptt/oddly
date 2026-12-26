# Oddly

[![CI](https://github.com/skraptt/oddly/actions/workflows/ci.yml/badge.svg)](https://github.com/skraptt/oddly/actions/workflows/ci.yml)

*Oddly well-timed trades on prediction markets.*

Oddly is an open-source tool that scans public Polymarket trading data and flags activity
that requires review: trading patterns that would be unusual if traders did not
already know an event's outcome. It is rule-based and explainable. Every alert
records which rule fired, with which thresholds, on which trades.

A flag is not a finding of wrongdoing. Plenty of flagged activity has an innocent
explanation (luck, public information read quickly, hedging elsewhere). Wallets
stay pseudonymous addresses: the tool does not try to link them to people.
Oddly is an independent project, not affiliated with Polymarket.

**Status:** v0.2.0. All four rules, the market outcome-risk score, the
backtest tools, a read-only dashboard and a daily live review queue work;
install with `pip install oddly-detector` or Docker. What
the backtests found, and how every threshold was chosen, is in
[`docs/methodology.md`](https://github.com/skraptt/oddly/blob/main/docs/methodology.md); the short version is under
[What the backtests found](#what-the-backtests-found).

**[Live demo](https://skraptt.github.io/oddly/)**: the
150 highest-scoring alerts from the backtest sample, as static pages, with
wallet addresses masked. **[Write-up](https://github.com/skraptt/oddly/blob/main/docs/writeup.md)**: what I built, how I
tested it, and which signals did not survive the test.

## Quick start

No API keys: both Polymarket APIs are public.

**From PyPI** (Python 3.12+). Data and config overrides go in the working
directory:

```bash
pip install oddly-detector   # or: uv tool install oddly-detector
                             # the command is still `oddly`
oddly init               # optional: copies the default config to ./config for editing
oddly live --days 3      # screen the last 3 days' resolved markets and run the rules
oddly serve              # browse the alerts at http://127.0.0.1:8000
```

**With Docker.** Everything is kept in the mounted directory, written as
your own user:

```bash
mkdir -p oddly-work
```

```bash
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/oddly-work:/work" ghcr.io/skraptt/oddly live --days 3
```

```bash
docker run --rm --user "$(id -u):$(id -g)" -p 8000:8000 -v "$PWD/oddly-work:/work" ghcr.io/skraptt/oddly serve --host 0.0.0.0
```

**From source**, for development (needs [uv](https://docs.astral.sh/uv/)):

```bash
git clone https://github.com/skraptt/oddly
cd oddly
uv sync
uv run pytest
```

Load a market, run the rules, look at the alerts:

```bash
# Market metadata (Gamma), resolution time and all taker-side trades (Data API),
# plus the full history of every wallet that bought >= 1,000 USDC in it
uv run oddly ingest-market 0x<condition_id> --wallet-histories-min-usdc 1000

# Run the enabled rules; writes data/reports/<run_id>/report.md
uv run oddly backtest

# Browse the alerts at http://127.0.0.1:8000
uv run oddly serve
```

Data goes to `data/` (gitignored): `data/raw/` holds every raw API response,
gzipped with the request that produced it, so nothing is fetched twice;
`data/oddly.duckdb` holds the normalized tables. Settings live in
`config/sources.yaml`, thresholds in `config/rules.yaml`. An installed
package reads `./config/<file>` when it exists and its bundled defaults
otherwise; the rules config hash in every report says which thresholds ran.

### More ways to load data

```bash
# Several markets at once
uv run oddly ingest-market --from-file markets.txt

# A wallet's full trade history (rules 1 and 3 need it), plus the metadata of
# every market it traded (rule 3 needs that to see its losses)
uv run oddly ingest-wallet 0x<wallet> --with-markets

# Historical fills from the Envio dataset (whole months between the two dates)
uv run oddly backfill --from 2024-10-01 --to 2024-11-30
uv run oddly backfill --from 2024-10-01 --to 2024-11-30 --source /path/to/local/mirror

# Run some rules over some period
uv run oddly backtest --from 2025-01-01 --to 2025-07-01 --only pre_resolution_concentration
```

### Reproducing the stratified backtest

The numbers in `docs/methodology.md` come from these steps. A set of
"surprise" markets alone flatters every late long shot, so a random control
sample is loaded next to it and both are weighted back to the population.

```bash
# 1. The sampling frame (filters in config/frame.yaml) and a seeded sample
uv run oddly build-frame --end-from 2023-12-15 --end-to 2026-08-31 \
    --sample 6000 --seed 1 --save data/sample.txt

# 2. Which sampled markets were surprises (winner still a long shot shortly
#    before the outcome became known), plus a seeded control sample of the rest
uv run oddly find-surprises --from-file data/sample.txt --save data/surprises.txt \
    --save-controls data/controls.txt --controls 1500 --seed 1

# 3. Load each set into its own database
uv run oddly --db data/surprise.duckdb ingest-market --from-file data/surprises.txt
uv run oddly --db data/control.duckdb ingest-market --from-file data/controls.txt

# 4. Weight both to the sample (264 of 6,000 were surprises in our run) and
#    compare winning with losing late long-shot positions
uv run oddly compare-strata --stratum surprise data/surprise.duckdb 264/6000 \
    --stratum control data/control.duckdb 5736/6000 --out data/reports/strata
```

Loading 1,500 control markets takes about five hours at the default request
rate.

## Dashboard

```bash
uv run oddly serve            # http://127.0.0.1:8000, reads the configured database
uv run oddly --db data/surprise.duckdb serve --port 8765
```

A thin, read-only FastAPI + HTMX app (htmx is vendored; no external calls, no
JavaScript build). It shows the alert list (filter by run, rule, score,
market and wallet), each alert's detail (why it scored as it did, the market
risk reason, thresholds, every trade, and a price chart around the trades)
and a market view (price history, alerts, largest buyers).

The same pages can be exported as a static site, for example for GitHub Pages.
Wallet addresses and transaction / trade ids are replaced by stable, salted
pseudonyms unless `--no-mask` is given:

```bash
uv run oddly export-site --sample surprise=data/surprise.duckdb \
  --sample control=data/control.duckdb --out site --top 150 \
  --story docs/demo/story.yaml
```

The site opens on a visual landing page: headline numbers and findings from
the story file, and swipeable cards for the most striking alerts (one per
market, with a sparkline of the price around the flagged trades). The full,
filterable list is `alerts.html`.

## Live review queue

```bash
uv run oddly --db data/live.duckdb live --days 3 \
  --story-template docs/demo/live.yaml --story-out data/live_story.yaml
uv run oddly export-site --sample live=data/live.duckdb --out live-site \
  --story data/live_story.yaml
```

`oddly live` lists markets whose end date falls in the last few days, keeps
those in the backtest frame (`config/frame.yaml`: resolved, binary, enough
volume, no sports games or recurring price and weather series), screens each
once for a surprise (the winner traded below 0.20 shortly before the outcome
became known), loads the surprises' trades and runs the rules over the whole
live database. "Live" means *just resolved*: rule 2 needs a known winner.
Coverage matches the backtest, so its findings and limits apply to the queue.
A first run over 7 days listed 6,149 markets with enough volume, 175 in the
frame, 16 surprises and 2 alerts.

The workflow in `.github/workflows/live.yml` runs this daily and publishes the
queue, with wallets pseudonymised, at `/live/` of the GitHub Pages site. The
database and the raw-response cache are carried between runs, and each run's
database is kept as an artifact for 30 days.

### Open-market watch list

```bash
uv run oddly --db data/watch.duckdb watch --site-out site/watch
```

The live queue looks at markets after they resolve; the watch list looks
before. Each run lists open markets that end within 7 days (same market types
as the frame) and records every wallet whose buys of one outcome below 0.20 in
the last 48 hours add up to at least 500 USDC
([`config/watch.yaml`](https://github.com/skraptt/oddly/blob/main/config/watch.yaml)).
An entry is written once, when it first qualifies, and never changed; its
outcome is joined only after the market resolves. That gives a forward track
record (wins against the wins its entry prices implied) that nobody can edit
after the fact. The public page, at `/live/watch/`, is market level: no
wallets. The first run watched 1,514 open markets and recorded 45 positions in
12 markets. The backtest found such buys priced about right on average, so
expect a lift near 1; the point is to test that out of sample.

## Rules

All thresholds live in [`config/rules.yaml`](https://github.com/skraptt/oddly/blob/main/config/rules.yaml); a copy of the
file is stored with every run (`rule_runs` table), and every alert's evidence
names the rule, its version, the thresholds, the measured values, the score
factors and each trade involved.

| Rule | Flags |
|---|---|
| `fresh_wallet_single_market` | a wallet's first trade was days before a large position, it trades only one or two markets, and the position is many times the market's median trade. Weighted 0.25: in the backtest these positions won as priced or worse |
| `pre_resolution_concentration` | large buys of a low-priced outcome shortly before the outcome became known, where that outcome won. "Became known" is read from the price (the start of the winner's final unbroken run at >= 0.90), because formal resolution often comes days later; it can be overridden per market. Wallets whose late long shots elsewhere won more often than priced score higher |
| `improbable_accuracy` | a wallet whose long-shot positions won far more often than their prices imply (exact Poisson-binomial p-value; only wallets whose full history and markets are loaded) |
| `coordinated_wallets` | wallets that keep buying the same outcome within seconds of each other, in markets that are most of what they trade. Shared funding is not checked: it needs chain data the public APIs do not serve |

Each rule scores 0 to 1 as a weighted mean of named factors (see each rule's
module docstring in `src/oddly/rules/`; weights in `rules.yaml`). The final
alert score is that times the market's **outcome-risk score**: high where a
few people know or decide the outcome (what a speaker says, appointments,
company announcements, awards), low where it is decided in public (games,
weather, prices, published statistics). The risk score is a keyword
heuristic in the `market_risk` section of `rules.yaml`; each alert records the
category and the text that matched, and any market can be overridden.

Rules 1 and 2 only use markets whose whole trade flow is loaded; rule 3 only
tests wallets whose whole history is loaded. Each backtest report compares
flagged positions with a baseline: positions bought at price *p* should win
about *p* of the time. There is no ground truth, so the report makes no claim
of precision.

## What the backtests found

From a stratified sample of 6,000 markets (264 surprise markets and 1,500
controls, weighted to the 33,976 markets in the frame), detailed in
[`docs/methodology.md`](https://github.com/skraptt/oddly/blob/main/docs/methodology.md):

- **Late long shots are priced about right.** Buys below 0.20 in the 48 hours
  before the outcome became known won 12.3% of the time against 12.1%
  implied (lift 1.02).
- **No single trade feature separates informed-looking positions from lucky
  ones** at this sample size. Effects that looked large in smaller samples
  (positions over 10,000 USDC, entry prices below 0.05) faded once enough
  losing positions were loaded. Each feature bucket is tested against the
  rest with a market-level bootstrap and corrected for the 16 comparisons
  made (Holm); none that points to an informed-looking position holds.
- **Large late buys at 0.20–0.50 win as priced too** (lift 0.95 over 2,588
  positions; 10k+ USDC: 1.01), so a rule for that band was tested and not
  added. Wallets that won such a position in another event did better (lift
  1.23), but five events carry most of it.
- **Last-hour long shots lose:** lift 0.27, the one comparison that holds
  after correction (Holm p = 0.016). Timing therefore carries no weight in
  rule 2's score.
- **The sample rules out strong effects, not small ones.** A lift would need
  to be about 2.3 to show in the whole sample; a lift of 1.5 would need about
  four times as many markets.
- **Wallets that looked improbably accurate were not.** Seven wallets that
  rule 3 would have flagged on the surprise markets alone looked ordinary
  once their full histories were loaded (lift 0.66–1.25).
- **New wallets are not informed wallets.** With wallet histories loaded
  for 564 markets, rule 1's 1,220 flags were mostly large bets on
  favourites, which won as priced; new wallets' large long-shot positions
  won about a quarter as often as priced (lift 0.28, 90%: 0.06–0.80).
- **Coordinated groups exist, but win as priced.** Rule 4 finds wallets that
  act together; on average they do not know more.
- **The market risk score points the right way, but on thin evidence.** Late
  long shots win more than priced in high-scored markets (lift 1.43) and far
  less in low-scored ones (0.26). The high tier's lift rests on one market,
  and the top-scored category (speaker mentions, lowered to 0.60 in v1.1) had
  lift 0.53. On a fresh hand-read sample of 80 markets the keyword
  classifier put 63 in the right category (59 before v1.1).

**Known cases.** On five publicly reported cases (market level, no wallets
named), the rules alerted on the reported outcome in four; both misses were
bought above rule 2's 0.20 price ceiling. In the flagged markets many other
wallets were flagged too. Details: [`docs/known-cases.md`](https://github.com/skraptt/oddly/blob/main/docs/known-cases.md).

So the tool is a way to find and explain activity worth a look, ranked
mostly by how plausible it is that a few people knew the outcome early. It
does not detect wrongdoing, and its alerts should be read that way.

## Limitations

- Rule 4 does not check shared funding (needs Polygon chain data).
- Rule 3 needs each candidate wallet's full history and every market it
  traded. Very active wallets take many requests; a history cut short with
  `--max-wallet-pages` stays marked incomplete and the wallet is not tested.
- The market outcome-risk score is a keyword heuristic and will misfire on
  some questions (17 of 80 in a fresh hand-read sample); every alert shows
  what matched, and markets can be overridden in the config. Its validation
  is in [`docs/methodology.md`](https://github.com/skraptt/oddly/blob/main/docs/methodology.md#validation).
- The Data API serves about three years of trades; older activity needs the
  backfill dataset.

## Data sources

| Source | Used for | Terms |
|---|---|---|
| [Polymarket Data API v2](https://data-api.polymarket.com/v2/openapi.json) | trades per market / wallet, resolution times | public, no key; [Polymarket Terms of Use](https://polymarket.com/tos) |
| [Polymarket Gamma API](https://gamma-api.polymarket.com/openapi.json) | market metadata, outcomes, final prices | public, no key; [Polymarket Terms of Use](https://polymarket.com/tos) |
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
  which `oddly` does not load.
- Size: about 1.17 billion `OrderFilled` events, 127 GB of monthly parquet files.
- Licence: [Creative Commons Attribution 4.0 (CC-BY-4.0)](https://creativecommons.org/licenses/by/4.0/),
  attribution to Envio (envio.dev). `oddly` does not redistribute the data; it
  reads it from the Hub or from your local copy.
- Not affiliated with or endorsed by Polymarket.

`oddly` reads these files: `order_filled/year=YYYY/month=MM.parquet`,
`position.parquet` (token → market and outcome index), `market_data.parquet`
(question, slug, outcome labels) and `condition.parquet` (on-chain payouts).
How fills become trade rows is documented in `src/oddly/ingest/backfill.py`.

Reading straight from `hf://` needs DuckDB's `httpfs` extension (downloaded from
`extensions.duckdb.org` on first use). For large backfills, mirror the files you
need locally and pass `--source`.

### Polymarket terms of use

Using the Polymarket APIs means accepting the
[Polymarket Terms of Use](https://polymarket.com/tos). Points that matter for
this project (version effective 11 August 2026; check the current text):

- The terms restrict access to Polymarket data, including derived and
  aggregated data, by professional capital-markets firms (for example
  exchanges and financial technology companies) and market data distributors,
  unless Polymarket agrees in writing. Alerts produced by `oddly` are derived
  data, so sharing or selling them to such firms needs that agreement.
- They prohibit automated scraping and say rate limits may change. `oddly`
  uses the official public APIs, respects their limits and caches every raw
  response so nothing is fetched twice.
- Access from some jurisdictions is restricted; see
  [Polymarket's geoblock list](https://docs.polymarket.com/api-reference/geoblock).

The MIT licence covers this code only. It grants no rights to Polymarket data.
This note is not legal advice.

## Contributing

Issues, new rules and better controls are welcome. See
[`CONTRIBUTING.md`](https://github.com/skraptt/oddly/blob/main/CONTRIBUTING.md) for the set-up, the ground rules and good
places to start.

## Licence

The code is released under the [MIT licence](https://github.com/skraptt/oddly/blob/main/LICENSE).

- Data you download with it keeps its own terms: the historical backfill
  dataset is CC-BY-4.0 (see "Backfill dataset and licence" above), and the
  Polymarket APIs have their own terms of use.
- The dashboard vendors [htmx](https://htmx.org) 2.0.11
  (`src/oddly/ui/static/htmx.min.js`), licensed under the Zero-Clause BSD
  licence.
