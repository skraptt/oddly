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
(the Data API's trade window), built by `pmad build-frame` from the Gamma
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
bootstrap that resamples markets within each stratum (`pmad compare-strata`).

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

### Consequences for the score (rule version 1.2)

- **Timing gets no weight.** The old timing factor rewarded buys close to the
  deciding time, but last-hour long-shot buys were the worst-performing group.
  The factor is still reported in every alert.
- **Repeat gets weight.** A new factor counts the wallet's late long-shot wins
  in other loaded markets (`repeat_saturate_wins` wins give 1). Each alert
  lists the other positions it counted, won and lost.
- **Size and price keep their weight.** The 10k+ and < 0.05 effects are
  striking but rest on a handful of markets; a larger control stratum
  (in progress) is needed before they can carry more.

### Limitations

- Wallet histories were not loaded for this run, so Rule 1 and wallet-age
  features could not be measured.
- The repeat factor depends on which markets are loaded: the same position
  can score differently in a small and a large database. The evidence lists
  what was counted, so the score can always be re-derived.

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
- **Which market.** An alert covers many markets; it is attached to the
  market of the wallet's most recent winning long shot, and its evidence
  lists every position, won and lost.
- **Not independent.** Positions on related markets (the same event in
  several markets) win or lose together, which makes streaks likelier than
  the p-value assumes. Review the listed positions with that in mind.
