# Oddly: looking for informed trading on Polymarket, and testing whether the signals are real

*Oddly is an open-source, rule-based anomaly detector for prediction markets.
This is how I built it, and the stratified backtest that took most of my first
ideas apart.*

**Code:** [github.com/skraptt/oddly](https://github.com/skraptt/oddly) ·
**Demo:** [skraptt.github.io/oddly](https://skraptt.github.io/oddly/)
(the 150 highest-scoring alerts, with wallets masked) ·
**Methodology:** [docs/methodology.md](methodology.md)

## TL;DR

- I built Oddly, a tool that scans public Polymarket trades and raises
  alerts that explain themselves: which rule fired, with which thresholds,
  on which trades, with the price path around them. It has four rules, a
  market outcome-risk score, a dashboard and a static export.
- I tested the obvious "someone knew" signals on a stratified sample of
  6,000 markets drawn from 33,976 resolved, non-sports binary markets
  that ended between December 2023 and August 2026. The headline: **late long-shot buys are priced about right.**
  They won 12.3% of the time against 12.1% implied by their prices.
- Several effects that looked large in a small sample (positions over
  10,000 USDC, entry prices below 0.05, wallets with long winning streaks)
  shrank or vanished once enough *losing* positions were loaded. One effect
  held in every run, in the opposite direction from intuition: **long shots
  bought in the last hour before the outcome became known lose** (lift 0.27).
- So the tool ranks activity worth a human look, mostly by how plausible it
  is that a few people knew the outcome early. It does not detect wrongdoing,
  and it says so on every page.

## Why this problem

Prediction markets are only useful if prices carry information honestly. The
uncomfortable case is a market whose outcome a handful of people know in
advance: what a speaker will say, who gets appointed, what a company will
announce, who wins an award. Anyone with that knowledge can buy the "unlikely"
side cheaply. Exchanges, regulators and journalists all want to find such
patterns. The hard part is not finding trades that *look* suspicious after the
fact; there are always some. It is telling them apart from luck, from fast
readers of public news and from hedgers.

I wanted a tool that is honest about that difference. That meant three
constraints from the start:

1. **Explainable first.** Rules only, no ML, until the rules have been
   tested. Every threshold lives in `config/rules.yaml`.
2. **Neutral language.** "Anomaly" and "flagged activity", never "insider".
   An alert is a pattern that requires review, not a finding.
3. **No de-anonymisation.** Wallets stay pseudonymous addresses. No ENS,
   social or off-chain lookups. The public demo masks them further.

## What the tool does

| Rule | Flags | Key design choice |
|---|---|---|
| 1. Fresh wallet, single market | A new wallet that trades one or a few markets with a position large for that market | Needs the wallet's complete history, or it does not fire. Weighted 0.25 since the backtest found no edge |
| 2. Pre-resolution concentration | Large buys of a long shot (< 0.20) in the 48h before the outcome became known, where that side won | "Known" is measured from the price (the winner trading ≥ 0.9 from then on), not the formal resolution, which can come days later |
| 3. Improbable accuracy | A wallet that wins long shots far more often than its entry prices imply | Exact Poisson-binomial tail; only wallets whose full history is loaded are tested |
| 4. Coordinated wallets | Wallets that buy the same outcome within 60s of each other across several markets | The shared markets must be most of what *both* wallets trade, so high-frequency wallets do not match everyone |

Each alert's **final score = rule score × market outcome-risk score**. The
risk score is a documented keyword heuristic: an appointment or an award
scores 0.85–0.90, "Will X say …" 0.60, an election 0.40, a sports game 0.15,
the weather 0.10. Its direction holds up in the backtest, its size does not
yet ([validation](methodology.md#validation)).
Every alert names the category, the field and the text that matched, and any
market can be overridden in config with a stated reason.

Every alert stores its evidence as JSON (measured values, thresholds, factor
weights, run id, config hash), so it can be re-derived from the stored raw
data and the config that produced it.

![An alert in the dashboard](img/alert.jpg)

## How I tested it

The trap in this problem is survivorship. Rule 2 only fires on long shots
that *won*, so of course its flagged positions win. The real question is
whether positions with the same features that *lost* are rarer than the
prices imply. Answering it means loading the losing side, which most
"look at this suspicious trade" analyses never do.

The design:

1. **Sampling frame.** 33,976 resolved binary markets that ended between
   December 2023 and August 2026, with ≥ 20,000 shares of volume, excluding
   sports games and auto-generated series (crypto up/down, price brackets,
   daily weather). Filters are in `config/frame.yaml`.
2. **Stratified sample.** A seeded random draw of 6,000 frame markets. 264
   of them (4.4%) were *surprises*: the eventual winner was still a long shot
   shortly before the outcome became known. All 264 were loaded, plus a seeded
   control sample of the rest: first 300 markets, then 1,500.
3. **Weighting.** Each position is weighted by its stratum's share of the
   population over the markets loaded from it, so rates describe the frame,
   not the surprise-heavy sample.
4. **Metric.** *Lift* = wins ÷ wins implied by the entry prices. 1 means the
   group won exactly as often as the market priced it. 90% intervals come from
   a bootstrap that resamples markets within each stratum.

In total that meant 3.8 million trades from the Polymarket Data API, cached
raw and never re-fetched, in DuckDB.

## What I found

![Lift by feature, 300 vs 1,500 control markets](img/lift.png)

*Hollow circles: 264 surprise + 300 control markets. Filled: 1,500 control
markets, with the 90% interval. In the bottom row the two estimates are equal.*

| Feature (late long-shot buys) | 300 controls | 1,500 controls | 90% interval |
|---|---:|---:|---|
| All (overall) | 0.80 | **1.02** | 0.56–1.63 |
| Last buy < 1h before the outcome was known | 0.24 | **0.27** | 0.06–0.59 |
| Position ≥ 10,000 USDC | 11.92 | **0.80** | 0.00–4.02 |
| Entry price < 0.05 | 8.29 | **6.96** | 0.83–12.61 |
| Wallet also won a late long shot elsewhere | 1.65 | **1.21** | 0.68–1.87 |
| 10–50% of the window's long-shot buying | 0.63 | **0.63** | 0.45–0.84 |

What I take from it:

- **Large positions looked like the smoking gun, and were not.** At 300
  controls, positions over 10,000 USDC won almost 12× as often as priced. That
  came from 7 positions in 3 surprise markets, and no control market had a
  position that size, so their loss rate was simply unknown. With 1,500
  controls such positions appear, and they lose. Lift 0.80.
- **Very cheap entries remain the strongest lead,** at 6.96. But the 55 wins
  behind it come from only 7 markets, and the interval now overlaps the
  overall rate. I treat it as a lead, not a finding.
- **Last-hour long shots lose.** In every run, long shots bought in the hour
  before the outcome became public won about a quarter as often as priced.
  The likeliest story is people buying "lottery tickets" as a market closes.
  Whatever the cause, being late is not evidence of knowing early.
- **Apparent streaks were a sampling artefact.** Loading only surprise
  markets made 7 wallets look improbably accurate (e.g. 5 wins in 5 long
  shots where 0.6 were expected, p ≤ 0.001). I then loaded their full
  histories and every market they traded, about 16,000 markets. All 7 turned
  out ordinary: 167–990 long-shot positions each, lift 0.66–1.25.
- **Coordination is real but not informative.** Rule 4 finds groups of
  wallets that clearly act as one. Their positions won as often as priced
  (lift 1.01, mostly favourites).

## What I changed because of it

The backtest fed straight back into the rules, and each change is versioned:

- **Timing weight set to 0.** Rule 2 used to reward buys close to the
  deciding moment; the data says those are the worst positions. The value is
  still reported in every alert.
- **The "repeat" factor was rebuilt, then down-weighted.** Version 1.2
  counted a wallet's late long-shot wins in other markets. That rewarded
  volume: a wallet with 12 wins in 52 positions scored the maximum.
  Version 1.3 counts *excess* wins over what the prices imply. When the
  larger control sample weakened the signal (1.65 → 1.21), version 1.4 halved
  its weight.
- **Complete markets only.** Loading wallet histories also loads partial
  markets, where only that wallet's trades are stored. On those, rules 1 and 2
  see a fake price path and a fake median trade, and they produced 39 spurious
  alerts. Both rules now require markets whose full trade flow was ingested.
- **The ranking leans on the outcome-risk score and on human review,** because
  no single trade feature separates informed-looking positions from lucky ones
  at this sample size. The tool says so in its own README.

## Engineering notes

- **Stack:** Python 3.12, uv, DuckDB, pydantic v2, httpx, FastAPI + HTMX for
  the dashboard (with vendored htmx and no JS build step), pytest.
- **Ingestion** reads the Data API's OpenAPI spec rather than guessing
  parameters. It caches every raw response, respects rate limits, records
  per-market and per-wallet coverage, and can load the public Hugging Face
  backfill of all CLOB fills for older periods.
- **Tests for every rule** use synthetic fixtures with known-positive and
  known-negative cases. Several design flaws were caught by fixtures, not by
  eye. Example: an overlap measure that let a high-frequency wallet "match" a
  focused one.
- **Reproducibility:** alerts carry a run id and config hash; the backtest
  report is regenerated by one command (`oddly compare-strata`).
- **The static demo** (`oddly export-site`) renders the same templates as the
  live dashboard with relative links. Wallets and transaction ids are replaced
  by salted pseudonyms, and a test checks that no address leaks.

## Limits and what I would do next

- **Shared funding (rule 4)** needs Polygon USDC transfer data, which the
  public Polymarket APIs do not serve. Every alert says `funding_checked:
  false`. That would be the first addition.
- **The risk score is keywords.** It was checked against a fresh hand-read
  sample (63 of 80 correct) and its misfires are visible, not hidden; Gamma's
  event tags or a larger labelled set would do better.
- **Sample size.** 264 surprises is enough to kill large effects, not to
  confirm small ones: a lift of 1.5 would need about four times as many
  markets. The next step is a larger surprise stratum.
- **Done since the first draft:** a daily live review queue
  ([/live/](https://skraptt.github.io/oddly/live/)), wallet histories for rule
  1 across 564 markets, Holm-corrected tests, a tested and rejected
  0.20–0.50 rule, and packaging (`pip install oddly-detector`, Docker).

Oddly is open source and looking for people to build it with:

- **Prediction markets and analytics firms:** happy to run a pilot on your
  own reviewed cases, or to adapt the rules to your data.
- **Researchers and contributors:** issues, new rules and better controls are
  welcome.
- **Grants and funding:** support would go into a larger backtest, Polygon
  funding data for rule 4, and running the live queue on more markets.

The best way to reach me is through the GitHub repository.

---

*Flagged activity is a pattern that requires human review, not a finding of
wrongdoing. Luck, fast reading of public news and hedging elsewhere produce
the same patterns. Wallets are pseudonymous addresses; no attempt is made to
identify who controls them. Data: Polymarket Data and Gamma APIs; historical
fills from a public CC-BY-4.0 dataset (see the README).*
