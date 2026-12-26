# Methodology

This document explains how the detector decides what to flag, and the
evidence behind each threshold and weight. Every number below is set in
`config/rules.yaml` (rules) or `config/frame.yaml` (backtest sampling frame);
nothing is hard-coded.

Flagged activity is a pattern that requires human review. It is not a finding
of wrongdoing: luck, quick reading of public news and hedging elsewhere all
produce the same patterns. Wallets stay pseudonymous addresses; the tool does
not try to identify who controls them.

## Backtest design

### Sampling frame

Markets whose scheduled end date falls between 2023-12-15 and 2026-08-31
(the Data API's trade window), built by `oddly build-frame` from the Gamma
listing:

- volume at least 20,000 shares;
- sports games excluded (any market with a game id, game start time or sports
  market type);
- auto-generated series excluded (crypto "up or down", price strikes,
  brackets, daily weather and similar; patterns in `config/frame.yaml`);
- resolved, binary.

Of 2.8 million listed markets, 33,976 meet these conditions.

### Stratified sample

A random sample of 6,000 frame markets (seed 1) was scanned for *surprises*:
markets whose eventual winner traded at a low price shortly before the end.
264 were surprises (4.4%). All of them were loaded, together with a seeded
random sample of the non-surprise markets (the control stratum).

Each position is weighted by its stratum's share of the sample divided by the
number of markets loaded from that stratum, so rates describe the whole frame
rather than the surprise-heavy sample. Ninety-percent intervals come from a
bootstrap that resamples markets within each stratum (`oddly compare-strata`).

**Lift** = wins / wins implied by the entry prices. A lift of 1 means the
group won exactly as often as the market priced it. Long shots usually have a
lift below 1 (the favourite–longshot bias).

## Rule 2: pre-resolution concentration

### Results (264 surprise + 300 control markets)

All late long-shot positions (buys below 0.20 within 48h before the deciding
time, at least 500 USDC, either outcome): 518 positions, weighted win rate
10.3% against 12.9% implied, **lift 0.80** (90%: 0.34–1.91). Rule 2 raises
about 0.046 alerts per market.

| Feature | Lift | 90% interval | Note |
|---|---:|---|---|
| Last buy < 1h before the deciding time | 0.24 | 0.06–0.60 | Clearly below the rest |
| Last buy 1–6h before | 1.45 | 0.40–3.25 | |
| Wallet also won a late long shot in another sampled market | 1.65 | 0.79–3.83 | Highest of the robust leads; not significant yet |
| No late long shots elsewhere | 0.72 | 0.28–1.70 | |
| Position ≥ 50% of the window's long-shot buying | 0.58 | 0.31–1.08 | An earlier small-sample lead that did not hold |
| Position 10k+ USDC | 11.92 | — | 7 positions in 3 surprise markets; no control market had one, so the loss rate is unknown |
| Entry price < 0.05 | 8.29 | 1.14–16.24 | 55 wins from only 7 markets |

### Results with a larger control stratum (264 surprise + 1,500 control markets)

The control stratum was enlarged fivefold (seed 2, drawn from the same
non-surprise markets). 959 late long-shot positions, 287 won; weighted win
rate 12.3% against 12.1% implied, **lift 1.02** (90%: 0.56–1.63). Across the
three runs the overall estimate moved 0.27 → 0.80 → 1.02 as the losing side
became measurable: late long shots are, on average, priced about right.

| Feature | 300 controls | 1,500 controls | 90% interval | Verdict |
|---|---:|---:|---|---|
| Last buy < 1h before the deciding time | 0.24 | **0.27** | 0.06–0.59 | Holds in every run: last-hour long shots lose |
| Position 10k+ USDC | 11.92 | **0.80** | 0.00–4.02 | Gone: the larger control stratum has such positions, and they lost |
| Entry price < 0.05 | 8.29 | **6.96** | 0.83–12.61 | No longer clear of the overall lift; 55 wins from 7 markets |
| Wallet won a late long shot elsewhere | 1.65 | **1.21** | 0.68–1.87 | Weaker; not significant |
| Position 10–50% of the window's long-shot buying | 0.63 | **0.63** | 0.45–0.84 | Slightly below the rest |

Rule 2 raises about 0.052 alerts per market (about 1,800 over the frame), and
rule 4 about 0.021 (about 700). Positions in rule 4's flagged groups won as
often as their prices implied (lift 1.01, mostly favourites): the rule finds
wallets that act together, not wallets that know more.

What this means: no single trade feature separates informed-looking late long
shots from lucky ones at this sample size. The timing weight of 0 is
supported; the repeat weight rests on a weaker signal than first measured and
is a candidate for a lower weight. The market outcome-risk score and human
review carry most of the weight in ranking alerts.

### Significance and sample size

Sixteen bucket comparisons were made above (nineteen once the market-risk
tiers below are added), and at a 90% level one or two
would clear their interval by chance alone. `oddly compare-strata` therefore
tests each bucket against the rest of the positions on the same bootstrap
draws (the ratio of the two lifts, resampling markets within each stratum,
1,000 draws) and corrects the p-values for the number of comparisons
(Holm-Bonferroni). Intervals in this run differ from the table above in the
second decimal because all statistics now share one set of draws.

| Bucket | Lift | vs rest (90%) | p | p (Holm) | Verdict |
|---|---:|---|---:|---:|---|
| Last buy < 1h before the deciding time | 0.27 | 0.22 (0.05–0.55) | 0.001 | **0.016** (0.019 of 19) | Holds: last-hour long shots lose |
| Entry price < 0.05 | 6.96 | 8.11 (1.50–12.04) | 0.042 | 0.63 | Does not survive correction |
| Entry price 0.10–0.20 | 0.75 | 0.32 (0.20–0.86) | 0.046 | 0.64 | Does not survive correction |
| Wallet won a late long shot elsewhere | 1.21 | 1.23 (0.79–2.07) | 0.42 | 1.00 | No difference |
| Position 10k+ USDC | 0.80 | 0.78 (0.08–2.85) | 0.69 | 1.00 | No difference |

One of sixteen comparisons holds after correction, and it is the one that
says *against* a signal: late long shots bought in the last hour before the
deciding time win less often than priced. No feature that would make a
position look informed holds.

Rule 4's flagged groups against its baseline: ratio 1.01 (90%: 0.99–1.03),
p = 0.49. Rule 2 cannot be tested this way, because it only flags the winning
side; its question is the bucket table above.

**How much data a finding would need.** With 959 late long-shot positions
from 1,764 markets, a group as large as the whole sample would need a lift of
about 2.3 before this design could tell it from 1 (one-sided 5% test, 80%
power, from the bootstrap spread). Smaller buckets need more. Detecting a
lift of 1.5 would take roughly four times as many markets in the same
strata; a lift of 2.0 about one and a half times as many. Until then, the
honest summary is that the sample is large enough to rule out strong effects
of single trade features, not small ones.

### Consequences for the score (rule versions 1.2 to 1.4)

- **Timing gets no weight.** The old timing factor rewarded buys close to the
  deciding time, but last-hour long-shot buys were the worst-performing group.
  The factor is still reported in every alert.
- **Repeat gets weight.** A new factor measures the wallet's *excess* late
  long-shot wins in other loaded markets: wins minus the wins their entry
  prices imply (`repeat_saturate_wins` excess wins give 1). Version 1.2
  counted wins alone, which rewarded wallets that simply buy many long shots
  (one had 12 wins in 52 positions and scored the maximum); 1.3 does not.
  Each alert lists the other positions it counted, won and lost. With 1,500
  control markets the signal behind it shrank (lift 1.65 → 1.21, not
  significant), so version 1.4 gives repeat half the weight of size and
  price.
- **Size and price keep their weight,** as a description of how large and
  how unlikely a bet was, not as predictors: with 1,500 control markets the
  10k+ USDC effect is gone (lift 0.80) and entries below 0.05 are no longer
  clear of the overall rate (6.96, 90%: 0.83–12.61).

### Candidate: late large buys at 0.20–0.50

Rule 2 only covers entries below 0.20. A candidate rule would cover the next
band: large buys at 0.20–0.50 within 48h before the deciding time, where that
side then wins. `oddly compare-strata --entry-price 0.20 0.50` measures the
same positions, both outcomes, on the same 264 surprise + 1,500 control
markets, with the same bootstrap and Holm correction (19 comparisons).

2,588 positions, 1,177 won; weighted win rate 33.7% against 35.5% implied,
**lift 0.95** (90%: 0.78–1.12). A group this size would need a lift of about
1.32 to be told apart from 1.

| Bucket | Lift | vs rest (90%) | p (Holm) | Verdict |
|---|---:|---|---:|---|
| Position 10k+ USDC | 1.01 | 1.07 (0.77–1.35) | 1.00 | No difference |
| Position 2k–10k USDC | 1.02 | 1.09 (0.93–1.23) | 1.00 | No difference |
| Last buy < 1h before | 0.92 | 0.97 (0.66–1.37) | 1.00 | No difference |
| Position ≥ 50% of the window's buying | 0.92 | 0.97 (0.72–1.30) | 1.00 | No difference |
| High market-risk tier | 1.22 | 1.62 (1.11–2.26) | 0.58 | Does not survive correction |
| Wallet won such a position in another sampled event | 1.23 | 1.44 (1.18–1.75) | **0.038** | Holds, but rests on a few events (below) |
| No such positions elsewhere | 0.82 | 0.68 (0.55–0.82) | **0.038** | The other side of the same split |

**Size, timing and share say nothing in this band.** Large late buys at
0.20–0.50 win as often as their prices imply, whatever their size. A rule
built on them would flag winners at the base rate. **The candidate is not
added.**

**The repeat split is the same signal as rule 3, and fragile.** 657
positions from 230 wallets in 203 markets fall in "won elsewhere". Five
events carry 74% of the excess wins (a monthly "who will he talk to" market,
a papal conclave, a ceasefire, a caucus runner-up, a strike date). Dropping
them leaves lift 1.07; dropping the top five wallets leaves 1.16. In the
control stratum alone the bucket's lift is 1.05. What remains looks like
traders with a good record in a few event families, which rule 3 already
measures across markets. It is not a reason for a new rule.

**Leave-one-event-out.** The "elsewhere" buckets now ignore other markets of
the same event: sibling markets ("by June" / "by July") resolve together, and
counting them would let a bucket predict its own outcome. In the < 0.20 band
the change is small (won elsewhere: 1.21, vs rest 1.21, p 0.46); the 0.20–0.50
result above already uses it and was the same under the old rule (lift 1.24).

### Complete markets only

Rules 1 and 2 read a market's whole trade flow (its median trade, its price
path). Loading a wallet's history with `--with-markets` stores the metadata
of every market it traded, but only that wallet's trades in them. Those
markets are left out: a market counts as complete when its trades were
ingested from the Data API (recorded in `ingest_coverage`) or it opened and
closed inside the backfilled months.

### Limitations

- Wallet histories were not loaded for this run, so Rule 1 and wallet-age
  features could not be measured here; see "Rule 1" below for the run that
  loaded them.
- The repeat factor depends on which markets are loaded: the same position
  can score differently in a small and a large database. The evidence lists
  what was counted, so the score can always be re-derived.

### Known cases

A check against five publicly reported cases, with what it does and does not
show, is in [known-cases.md](known-cases.md).

## Rule 1: fresh wallet, single market

Rule 1 needs each candidate wallet's complete history: a wallet looks new
and focused when only the sampled markets are loaded. Candidates are
narrowed first from what is stored (stored history can only make a wallet
look newer and more focused than it is, so nobody the rule could flag is
skipped), and wallets seen in three or more sampled markets are dropped.

Loaded: all 264 surprise markets, and a random 300 of the 1,500 control
markets (seed 3), weighted as 300 markets standing for the control share
(`compare-strata --markets`). 6,264 wallet histories, one page of up to
1,000 trades each; the 232 wallets with more trades stay marked incomplete
and are not tested. Rules config `7c2bdbbe884a666c`.

| Group | Positions | Won | Implied | Lift | 90% interval |
|---|---:|---:|---:|---:|---|
| Rule 1 flagged | 1,220 | 1,086 | 95.0% | 0.99 | 0.82–1.00 |
| Baseline (positions ≥ 1,000 USDC) | 17,231 | 12,645 | 83.8% | 1.01 | 1.00–1.02 |
| Flagged, entry < 0.35 | 83 | 18 | | **0.28** | 0.06–0.80 |
| Flagged, entry 0.35–0.80 | 69 | 23 | | 0.44 | 0.20–0.78 |
| Flagged, entry ≥ 0.80 | 1,068 | 1,045 | | 1.00 | 1.00–1.04 |

- **Rule 1 finds new wallets, not informed ones.** Flagged against baseline:
  ratio 0.98 (90%: 0.82–0.99), p = 0.002, i.e. flagged positions win
  slightly *less* often than ordinary large positions.
- **Most flags are favourites.** 88% of flagged positions were bought at
  0.80 or more and won exactly as priced. A new wallet putting a large sum
  on a near-certain outcome is common and ordinary.
- **New wallets' long shots lose.** The pattern in the reported Nobel case,
  a new wallet taking a large long-shot position, won about a quarter as
  often as priced across the sample. Among late long shots (rule 2's
  baseline), the 34 bought by wallets at most 7 days old had lift 0.72
  (90%: 0.06–2.00), no different from established wallets.
- **Volume.** About 3.6 flags per market, against 0.05 for rule 2: rule 1
  as configured would dominate a reviewer's queue with ordinary activity.
- **Known case.** The Nobel case's best rule-1 alert (score 0.85) ranks at
  the 29th percentile of the 1,220 rule-1 alerts in this sample: the score
  does not single it out.

Consequence: rule 1 is a description ("this wallet is new and focused"),
not a signal. Since version 1.2 its score is multiplied by `rule_weight`
(0.25 in the shipped config), so its alerts stay visible and explain
themselves but rank below the other rules'; every alert records the weight.
Folding it into other rules as a factor instead remains an option.

## Rule 3: improbable accuracy

A wallet's *long-shot positions* are its held positions (at most half the
shares sold back) in resolved markets, bought at an average price below
`max_entry_price`. If every entry price were a fair estimate, the wallet's
number of wins would follow a Poisson-binomial distribution with those
prices as probabilities. The rule computes the exact chance of at least the
observed number of wins (the p-value) and flags wallets that clear
`min_positions`, `min_wins`, `min_lift` and `max_p_value`.

- **Multiple testing.** Thousands of wallets are tested; at p ≤ 0.001 about
  one in a thousand crosses the line by luck. The p-value is not corrected,
  but every alert reports how many wallets were tested in the same run.
- **Complete histories only.** Wins mean nothing without the losses. A
  database built from surprising markets would show a wallet's wins there and
  hide its losses elsewhere, so by default only wallets whose full trade
  history is loaded are tested.
  On the 264 surprise markets, dropping this requirement gives 7 wallets
  with p ≤ 0.001 (e.g. 5 wins in 5 long shots where 0.6 were expected).
  With their full histories and every market they traded loaded (about
  16,000 markets), all 7 look ordinary: 167–990 long-shot positions each,
  lift 0.66–1.25, smallest p 0.05. The streaks were an artefact of loading
  only surprising markets.
- **Which market.** An alert covers many markets; it is attached to the
  market of the wallet's most recent winning long shot, and its evidence
  lists every position, won and lost.
- **Not independent.** Positions on related markets (the same event in
  several markets) win or lose together, which makes streaks likelier than
  the p-value assumes. Review the listed positions with that in mind.

## Market outcome-risk score

The same trade pattern means more in a market whose outcome a few people know
or decide in advance (what a speaker will say, whom a president will meet,
who gets appointed, what a company will announce, who wins an award) than in
one decided in public (a game, the weather, a price, a scheduled statistic).
Each alert's **final score = rule score × market outcome-risk score**; both
are stored in the evidence, with the reason for the risk score.

v1 is a keyword heuristic in the `market_risk` section of `config/rules.yaml`.
Categories are tried in order against the question, slug and event slug, and
the first match sets the score; unmatched markets get `default_score` (0.5).
Gamma's category field is empty for most markets, so it is not used.

| Category | Score | Examples |
|---|---:|---|
| election_outcomes | 0.40 | "next prime minister after the 2025 election", presidential nominations |
| speaker_mentions | 0.60 | "Will Trump say …", tweet counts (0.90 in v1.0) |
| awards | 0.85 | Oscars, Grammys, Eurovision |
| appointments_and_departures | 0.90 | nominations, resignations, next pope |
| personal_actions | 0.85 | meets with, endorses, sues |
| government_decisions | 0.70 | pardons, executive orders, strikes, court rulings, Fed |
| team_decisions | 0.85 | draft picks, trades, signings |
| corporate_and_product | 0.85 | launches, listings, earnings beats, purchases |
| elections_and_primaries | 0.40 | elections, primaries, turnout |
| sports | 0.15 | games, races, tournaments, esports |
| weather | 0.10 | temperature, storms, earthquakes, wildfires |
| online_views_and_rankings | 0.30 | video views, app-store ranks |
| prices_and_published_data | 0.15 | prices, CPI, polls, box office |

On the 264 surprise markets of the backtest sample, 10% fell to the default.
The patterns will misfire on some questions; every alert names the category,
the field and the text that matched, and any market can be overridden by
condition id or slug with a stated reason.

### Validation

Measured on version 1.0 of the score (the changes in 1.1 follow below).

The score makes a testable claim: where a few people know the outcome early,
late long shots on the eventual winner should win more often than their
prices imply. The stratified backtest groups rule 2's baseline positions
(959 late long shots, either outcome) by their market's score:

| Tier | Positions | Won | Lift | 90% interval | vs rest | p (Holm, of 19) |
|---|---:|---:|---:|---|---|---:|
| high (≥ 0.7) | 588 | 222 | 1.43 | 0.62–2.57 | 2.72 (0.99–6.11) | 1.00 |
| middle (0.3–0.7) | 248 | 53 | 0.70 | 0.36–1.20 | 0.62 (0.26–1.64) | 1.00 |
| low (< 0.3) | 123 | 12 | 0.26 | 0.10–0.58 | 0.22 (0.08–0.63) | 0.25 |

- **The order is right.** Lift falls from high to middle to low, as the
  score predicts. High against low, the comparison the score itself implies:
  ratio 5.5 (90%: 1.6–16.1), p = 0.019 as a single test. Counted among all
  nineteen bucket comparisons it does not hold.
- **The high tier rests on one market.** "US x Iran ceasefire by April 7?"
  carries 44% of the high tier's weighted wins. Without it the tier's lift is
  0.85; without the top three, 0.61. What the score reliably separates is the
  low tier, where late long shots lose (sports, prices, published data: the
  favourite–longshot bias), not a high tier where they win.
- **Speaker mentions do not behave as scored.** The highest-scored category
  (0.90; mostly tweet counts and "will X say Y") has lift 0.53 (90%:
  0.25–0.94) over 55 markets. Its score is a candidate for lowering.
- **Classifier accuracy.** In a random sample of 80 resolved control markets,
  read by hand (one reader, so a judgement, not ground truth), 61 got a
  sensible tier, 13 a clearly wrong one and 6 were debatable. Most errors are
  markets that fell to the default (12 of 80; 10 of them have an obvious
  tier: "Wimbledon", "crude oil", "traded to", "NFL Draft" first pick,
  published case counts) or keywords that match the wrong sense (a PM "after
  the 2025 election" scored as an appointment, a conviction "before the
  election" as an election; voted sports awards such as MVP scored as sports).
- **Known cases.** Of the six case markets, two scored high (Nobel 0.85;
  both Iran strike markets 0.70), two fell to the default (0.50: Maduro out,
  Axiom accused) and one scored low (0.30: Google Year in Search).

Verdict: the score's direction is supported, its size is not measured, and
the evidence for the high tier is one market deep. Until a larger sample
says more, treat it as a ranking aid that mainly pushes public-event markets
down, and read the category behind every alert's score.

#### Version 1.1

Changes, all in `config/rules.yaml`:

- `speaker_mentions` 0.90 → 0.60, for the lift of 0.53 above.
- Two new categories, tried before the ones they would be confused with:
  `election_outcomes` (0.40; offices filled "after the … election",
  presidential nominations) and `team_decisions` (0.85; drafts, trades,
  signings).
- New patterns for misses found in hand-read samples: season awards voted by
  a panel (MVP, Defensive Player of the Year, Cy Young …) as awards; "out by
  <date>" as a departure; "speak at", "settle with", "accused of" as personal
  actions; convictions, repeals and lockdown orders as government decisions;
  "purchase" as corporate; tennis majors, "group stage" and "knocked out" as
  sports; oil, gold, box-office gross, case counts and border encounters as
  published data.

How it was checked: patterns were written from two hand-read samples of 80
control markets each. A third sample of 80, drawn afterwards (seed 11,
excluding the first two) and labelled before either version was run on it,
is the fair test: **59 of 80 correct under v1.0, 63 of 80 under v1.1**;
markets left at the default fell from 19 to 15. Most remaining misses are
still defaults (the Kentucky Derby, valuations, "best AI model", visits and
attendances, an ETF approval).

What not to read into it: under v1.1 the high tier's lift in the backtest
rises to 1.90 (90%: 0.72–3.46) and high against low to p = 0.009, but that
is circular, since speaker mentions left the high tier because of this very
data. The high tier still rests on one market (lift 1.10 without it). The
known cases' percentiles also rose (see [known-cases.md](known-cases.md)),
partly because two of them were among the misses reviewed. A fair test of
v1.1 needs markets the patterns were not written from.

## Rule 4: coordinated wallets

Two wallets *co-enter* a market when they buy the same outcome within
`max_gap_seconds` of each other, in separate transactions, as takers (makers
filled by one order trade at the same moment without choosing to). A pair
qualifies when it co-enters in at least `min_shared_markets` markets and those
markets are at least `min_overlap_share` of the markets the *more* active of
the two bought in. Qualifying pairs are joined into groups.

- **Why the overlap share.** News makes many wallets buy at once, and
  high-frequency wallets are in every market, so they meet everyone by chance.
  Requiring the shared markets to be most of what *both* wallets trade leaves
  wallets that act as a unit.
- **Loaded markets only.** The overlap is measured over the markets in the
  database. Without the wallets' full histories, every wallet looks more
  focused than it is; the alert text says "loaded markets" for that reason.
- **Shared funding is not checked.** The brief also names wallets funded from
  the same source. That needs Polygon chain data (USDC transfers), which the
  public Polymarket APIs do not serve. Every alert states
  `funding_checked: false`.

On the 264 surprise markets (577,000 trades) the rule raised 7 group alerts
in about a second.

## Open-market watch list

The backtest can only look at markets whose outcome is already known, and the
frame was chosen after the fact. The watch list is the out-of-sample check.
Every day `oddly watch` lists open markets ending within `ends_within_days`
(7), keeps the frame's market types (binary, at least 20,000 shares of volume,
no sports games or recurring price and weather series), and reads the last
`window_hours` (48) of buys of at least `min_trade_usdc` (50 USDC) in those
markets from the Data API, 20 markets per request, newest first. A wallet's
buys of one outcome below `max_entry_price` (0.20) are summed; at least
`min_position_usdc` (500) makes an entry.

Design choices:

- **Frozen at first sight.** `watch_entries` is insert-only, keyed by wallet,
  market and outcome. Later buys do not change the entry, so its size and
  entry price are what was known when it was recorded.
- **Scored after resolution.** Outcomes are joined from `markets`, refreshed
  each run for every watched market that has not resolved. The track record is
  wins against the sum of entry prices (lift), with a 90% interval from a
  market-level bootstrap, since positions in one market share its outcome.
- **Pre-registered.** Thresholds are the ones the backtest tested (rule 2's
  price and size, its 48-hour window), fixed in `config/watch.yaml` with a
  version and hash stored on every entry and run. Changing them starts a new
  version, not a rewrite of old entries.
- **Market level in public.** The page groups entries by market and shows no
  wallets; the database keeps the transactions each entry was built from, so
  it can be re-derived.

Limits: fills below `min_trade_usdc` are not read, so a position built from
many small fills is missed; the window is measured from the run, not from the
outcome becoming known, so this is "late" only in the sense of "close to the
end date"; and a market that resolves early, before its end date, can be
missed if it leaves the listing before a run sees it. The backtest predicts a
lift near 1 (late long shots at 0.20 or below were priced about right); a
lift clearly above 1 over a few hundred resolved markets would contradict it.

