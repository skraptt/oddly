"""Market-level bootstrap for the stratified backtest.

Positions in one market share its outcome, so they are not independent: the
unit that is resampled is the market, within each stratum, and markets with no
position of a group still count (they are drawn as empty). Every statistic in a
report uses the same draws, so two groups can be compared rep by rep (a paired
bootstrap): the ratio of their lifts gets an interval and a two-sided p-value.

When many buckets are compared, some clear a 90% interval by chance alone.
`holm` adjusts the p-values for that (Holm-Bonferroni), so "holds after
correction" means the difference survives the number of comparisons made.

`min_detectable_lift` answers a planning question: how large would a group's
lift have to be, relative to a lift of 1, before a sample this size could tell
it apart (one-sided 5% test, 80% power)? It is an approximation from the
bootstrap spread on the log scale.
"""

from __future__ import annotations

import math
import random
from array import array
from collections.abc import Iterable, Mapping, Sequence

# z(0.95) + z(0.80): one-sided 5% test with 80% power.
_Z_DETECT = 1.6449 + 0.8416

Totals = list[tuple[float, float] | None]  # per rep: (weighted wins, weighted expected wins)


class MarketBootstrap:
    """Draws markets with replacement within each stratum, once, for all statistics."""

    def __init__(self, strata: Sequence[tuple[Sequence[str], float]], reps: int = 1000, seed: int = 0):
        """`strata`: per stratum, its resolved market ids and the weight of one position in it."""
        rng = random.Random(seed)
        self.reps = reps
        self.index = [{m: i for i, m in enumerate(sorted(ids))} for ids, _ in strata]
        self.weights = [w for _, w in strata]
        self.draws: list[list[array]] = []
        for _ in range(reps):
            rep = []
            for ids, _ in strata:
                n = len(ids)
                counts = array("H", [0]) * n
                for _ in range(n):
                    counts[rng.randrange(n)] += 1
                rep.append(counts)
            self.draws.append(rep)

    def totals(self, per_market: Sequence[Mapping[str, tuple[float, float]]]) -> list[tuple[float, float]]:
        """Weighted (wins, expected wins) of each rep. `per_market[s]` maps a market of stratum s
        to the group's (wins, expected wins) in it."""
        cells = []
        for s, values in enumerate(per_market):
            idx, w = self.index[s], self.weights[s]
            for market, (wins, exp) in values.items():
                if market not in idx:
                    raise ValueError(f"market {market} is not among stratum {s}'s resolved markets")
                cells.append((s, idx[market], w * wins, w * exp))
        out = []
        for rep in self.draws:
            wins = exp = 0.0
            for s, i, cw, ce in cells:
                k = rep[s][i]
                if k:
                    wins += k * cw
                    exp += k * ce
            out.append((wins, exp))
        return out


def by_market(rows: Iterable[Mapping], won: str = "won", price: str = "avg_price") -> dict[str, tuple[float, float]]:
    """Positions -> {condition_id: (wins, expected wins)}."""
    out: dict[str, list[float]] = {}
    for p in rows:
        cell = out.setdefault(p["condition_id"], [0.0, 0.0])
        cell[0] += 1.0 if p[won] else 0.0
        cell[1] += p[price]
    return {k: (v[0], v[1]) for k, v in out.items()}


def subtract(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Rep-by-rep a - b: the rest of a group once a bucket is taken out."""
    return [(wa - wb, ea - eb) for (wa, ea), (wb, eb) in zip(a, b, strict=True)]


def _lifts(totals: list[tuple[float, float]]) -> list[float]:
    return [w / e for w, e in totals if e > 1e-12]


def _quantiles(xs: list[float], level: float) -> tuple[float, float]:
    xs = sorted(xs)
    tail = (1 - level) / 2
    return xs[int(tail * len(xs))], xs[max(0, math.ceil((1 - tail) * len(xs)) - 1)]


def lift_interval(totals: list[tuple[float, float]], level: float = 0.90) -> tuple[float, float] | None:
    """Percentile interval of the lift; None when fewer than 90% of reps drew any expected win."""
    lifts = _lifts(totals)
    if not totals or len(lifts) < 0.9 * len(totals):
        return None
    return _quantiles(lifts, level)


def ratio_test(
    a: list[tuple[float, float]], b: list[tuple[float, float]], level: float = 0.90
) -> dict[str, float | tuple[float, float]] | None:
    """Paired bootstrap of lift(a) / lift(b): interval and two-sided p-value for ratio = 1.

    Reps where either lift is undefined or b's lift is zero are dropped; with fewer than
    90% usable reps the test is not reported.
    """
    ratios = []
    for (wa, ea), (wb, eb) in zip(a, b, strict=True):
        if ea > 1e-12 and eb > 1e-12 and wb > 1e-12:
            ratios.append((wa / ea) / (wb / eb))
    if not a or len(ratios) < 0.9 * len(a):
        return None
    below = sum(1 for r in ratios if r <= 1) / len(ratios)
    above = sum(1 for r in ratios if r >= 1) / len(ratios)
    # The smallest p a finite bootstrap can show is about 1 / reps.
    p = max(min(1.0, 2 * min(below, above)), 1 / len(ratios))
    return {"interval": _quantiles(ratios, level), "p": p}


def holm(pvalues: Sequence[float | None]) -> list[float | None]:
    """Holm-Bonferroni adjusted p-values; None entries are skipped and stay None."""
    present = sorted((p, i) for i, p in enumerate(pvalues) if p is not None)
    m = len(present)
    out: list[float | None] = [None] * len(pvalues)
    running = 0.0
    for rank, (p, i) in enumerate(present):
        running = max(running, min(1.0, (m - rank) * p))
        out[i] = running
    return out


def min_detectable_lift(totals: list[tuple[float, float]]) -> float | None:
    """Lift a group of this size would need to differ from 1 (one-sided 5%, 80% power).

    Uses the bootstrap spread of log(lift); None when many reps drew no win at all,
    since the log scale breaks down there.
    """
    logs = [math.log(x) for x in _lifts(totals) if x > 0]
    if len(logs) < 0.9 * len(totals) or len(logs) < 2:
        return None
    mean = sum(logs) / len(logs)
    sd = math.sqrt(sum((x - mean) ** 2 for x in logs) / (len(logs) - 1))
    return math.exp(_Z_DETECT * sd)
