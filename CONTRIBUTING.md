# Contributing to Oddly

Thanks for looking. Issues, new rules, better controls and support for other
prediction markets are all welcome.

## Set up

```bash
git clone https://github.com/skraptt/oddly
cd oddly
uv sync
uv run pytest
uvx ruff check src tests
```

No API keys are needed. Data goes to `data/`, which is gitignored: never
commit raw responses, DuckDB files or backfill parquet.

## Ground rules

These come from the project's principles and apply to code, docs and alert
text alike:

- **"Anomaly", never "insider".** Use neutral language: "anomaly", "flagged
  activity", "requires review". The tool never claims wrongdoing.
- **No de-anonymisation.** Do not link wallets to people: no ENS or social
  lookups, no off-chain enrichment. In issues and PRs, refer to markets by
  condition id or slug, not to wallets or names.
- **Explainable and reproducible.** Every alert must say which rule fired,
  with which thresholds, on which trades, and be re-derivable from stored raw
  data plus the rule config.
- **Thresholds live in `config/rules.yaml`,** never in code.
- **Respect rate limits.** Cache raw responses and never re-fetch what is
  already stored.

## Adding or changing a rule

1. Put the rule in its own module under `src/oddly/rules/`, implementing the
   common interface in `rules/base.py`.
2. Add its thresholds and a `version` to `config/rules.yaml`. Bump the version
   whenever its logic or defaults change.
3. Write tests with synthetic fixtures (see `tests/rule_fixtures.py`) that
   cover at least one known-positive and one known-negative case.
4. Say in the PR how the rule does in the stratified backtest
   (`oddly compare-strata`, see the README), or why it cannot be measured yet.
   A rule that does not beat the base rate can still be useful, but the docs
   must say so.

## Good places to start

- Rules 1 and 2 have not been measured with wallet histories loaded.
- Rule 4 does not check shared funding (needs Polygon chain data).
- The market outcome-risk score is a keyword heuristic; better patterns or a
  way to validate it are welcome.
- Support for prediction markets other than Polymarket.

## Pull requests

Keep them small, with tests, and run `uv run pytest` and
`uvx ruff check src tests` before pushing. CI runs both on every PR.
