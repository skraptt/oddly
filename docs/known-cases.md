# Known cases

The stratified backtest ([methodology](methodology.md)) measures calibration:
do flagged positions win more often than their prices imply? It needs no
labels, but it cannot say whether the rules catch what a reviewer would want
caught. This page checks that on a short list of publicly reported cases.

**Short version:** the rules raised an alert on the reported outcome in 4 of
5 cases. The best rule-2 alert in those markets ranked between the 92nd and
100th percentile of rule-2 alerts in the backtest sample (74th to 98th before
the risk score's v1.1 patterns, which were partly written with two of these
cases in view; see below). Both misses are
explained by rule 2's 0.20 price ceiling. In the flagged markets the rules
also flagged many other wallets, so an alert points a reviewer at a market,
not at a culprit.

## The cases

[`config/known_cases.yaml`](../config/known_cases.yaml) lists five cases
(six markets) where news reports or official inquiries described suspicious
trading on a specific market, the suspicious side won, and the market is
binary and resolved. The file is market-level only: it names no person,
account or wallet, and this check never tries to match a report to a wallet.
A report is not a finding of wrongdoing; some cases led to charges, none had
been decided in court when the list was made.

| Case | Market | Reported |
|---|---|---|
| Nobel Peace Prize 2025 | Will María Corina Machado win the Nobel Peace Prize in 2025? | 2025-10-10 |
| Maduro, January 2026 | Maduro out by January 31, 2026? | 2026-04-23 |
| US strikes on Iran, June 2025 | US military action against Iran by Saturday? / before July? | 2025-06-22 |
| Google Year in Search 2025 | Will d4vd rank in Google's Top 5 Most Searched People of 2025? | 2025-12-04 |
| On-chain investigation, February 2026 | Will Axiom be accused of insider trading? | 2026-02-26 |

Sources for each case are in the YAML file. A case of suspicious bets on an
October 2026 election was left out: the reports do not identify one market.

## Results

Rules config `7c2bdbbe884a666c` (market risk v1.1). Each case market's trades were loaded from
the Data API (`oddly ingest-market`), the rules were run, and
`oddly eval-cases` ranked each case alert against the alerts of the **same
rule** in the backtest's surprise and control samples (285 + 40 alerts,
of which 287 from rule 2).

| Case | Market (outcome Yes) | Rule | Alerts on outcome | Best score | Percentile vs same rule |
|---|---|---|---:|---:|---:|
| Nobel | Machado | fresh wallet (rule 1) | 9 | 0.85 | – |
| Nobel | Machado | pre-resolution (rule 2) | 1 | 0.36 | 92 |
| Maduro | out by January 31 | rule 2 | 14 | 0.59 | 100 |
| US strikes on Iran | by Saturday | rule 2 | 35 | 0.43 | 98 |
| US strikes on Iran | before July | none | 0 | – | – |
| Google Year in Search | d4vd | none | 0 | – | – |
| Investigation | Axiom | rule 2 | 44 | 0.42 | 97 |

**Not an independent result.** Under market risk v1.0 the Maduro and Axiom
markets fell to the default score (0.50) and ranked at the 89th and 74th
percentile (best scores 0.33 and 0.25). Version 1.1 added the patterns "out
by <date>" (departures, 0.90) and "accused of" (personal actions, 0.85),
found while reviewing misclassified markets, these two among them. The
patterns are general, but they were not written blind to these cases, so the
rise is expected and does not show that the score works.

Rule 1 has no reference in this table: the backtest sample above was loaded
without wallet histories, so rule 1 could not fire there. Its nine alerts in
the Nobel market are wallets whose first trade was days before a large
position, which matches the reports of newly opened accounts. A later run
that loaded wallet histories for the surprise markets and 300 control
markets ([methodology](methodology.md#rule-1-fresh-wallet-single-market))
gives rule 1 a reference of 1,220 alerts: the best Nobel alert (0.85) ranks
at the 29th percentile, so rule 1's score does not single it out.

## What it shows

- **The rules point at the right markets.** Four of five reported cases get
  an alert on the reported outcome, and in all four the best rule-2 alert is
  in the top 8% of rule-2 alerts in the backtest sample (in three of four
  before v1.1 of the risk score).
- **They do not single out a wallet.** In the flagged markets rule 2 raised
  14, 35 and 44 alerts. Many wallets bought the long shot late and won, as
  they do in any surprise market. A reviewer would get the market and a list
  to work through, which is how the tool is meant to be used.
- **Both misses are the price ceiling.** In "before July" the Yes price was
  0.38 two days before the strikes and 0.57 an hour before, so no buy counted
  as a long shot; about 810,000 USDC of Yes was bought at 0.20–0.50 in the
  48 hours before. In the Google market Yes traded at 0.24–0.38; the reported
  pattern there was a run of correct bets across about 20 related markets,
  which is rule 3's job and needs every one of those markets and the wallets'
  full histories (only one market was loaded).
- **A candidate rule.** Large buys at 0.20–0.50 shortly before the deciding
  time are invisible to rule 2. Before adding a rule for them, the same
  stratified backtest has to show they beat their prices: mid-priced late
  buys are common, and most will be ordinary.

## Limits

- Five cases. They were reported because a pattern was visible on the public
  order flow, which is what the rules look for, so this flatters the rules.
  Cases nobody noticed are not on any list.
- The deciding time is read from the price (the start of the winner's final
  run at ≥ 0.90), not from when information leaked.
- Ranking is against the alerts of a weighted backtest sample, pooled without
  weights; the percentiles are a guide, not a calibrated probability.
- Nothing here says that any flagged wallet had prior knowledge.

## Reproduce

```bash
grep -oE '0x[0-9a-f]{64}' config/known_cases.yaml > data/cases.txt
uv run oddly --db data/cases.duckdb ingest-market --from-file data/cases.txt
uv run oddly --db data/cases.duckdb backtest
uv run oddly --db data/cases.duckdb eval-cases \
    --reference surprise=data/surprise.duckdb --reference control=data/control.duckdb
```

Add `--wallet-histories-for-rule1` to the ingest to let rule 1 run; it can take
hours for busy markets.

---

*Flagged activity is a pattern that requires human review, not a finding of
wrongdoing. Luck, fast reading of public news and hedging elsewhere produce
the same patterns. Wallets are pseudonymous addresses; no attempt is made to
identify who controls them.*
