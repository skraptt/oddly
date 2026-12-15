import pytest

from oddly.backtest.stats import (
    MarketBootstrap,
    by_market,
    holm,
    lift_interval,
    min_detectable_lift,
    ratio_test,
    subtract,
)


def _markets(n: int, prefix: str) -> list[str]:
    return [f"{prefix}{i:04d}" for i in range(n)]


def _sample(n_markets: int, win_every: int, prefix: str = "m") -> dict[str, tuple[float, float]]:
    """One position per market at price 0.10; every `win_every`-th market wins."""
    return {m: (1.0 if i % win_every == 0 else 0.0, 0.10) for i, m in enumerate(_markets(n_markets, prefix))}


def test_holm_matches_hand_computation():
    # Sorted 0.01, 0.02, 0.04 with m = 3 -> 0.03, 0.04, 0.04 (monotone), None stays None.
    assert holm([0.04, None, 0.01, 0.02]) == pytest.approx([0.04, None, 0.03, 0.04])
    assert holm([0.6, 0.9]) == [1.0, 1.0]
    assert holm([]) == []


def test_by_market_sums_positions_per_market():
    rows = [
        {"condition_id": "a", "won": True, "avg_price": 0.1},
        {"condition_id": "a", "won": False, "avg_price": 0.2},
        {"condition_id": "b", "won": False, "avg_price": 0.05},
    ]
    assert by_market(rows) == {"a": (1.0, pytest.approx(0.3)), "b": (0.0, 0.05)}


def test_bootstrap_rejects_unknown_market():
    boot = MarketBootstrap([(["a", "b"], 1.0)], reps=10)
    with pytest.raises(ValueError):
        boot.totals([{"zz": (1.0, 0.1)}])


def test_bootstrap_is_reproducible_and_counts_empty_markets():
    ids = _markets(50, "m")
    values = [{ids[0]: (1.0, 0.1)}]  # one position in one of 50 markets
    a = MarketBootstrap([(ids, 1.0)], reps=200, seed=7).totals(values)
    b = MarketBootstrap([(ids, 1.0)], reps=200, seed=7).totals(values)
    assert a == b
    # The lone market is often not drawn at all: lift is then undefined, so no interval.
    assert any(e == 0 for _, e in a)
    assert lift_interval(a) is None


def test_known_positive_group_differs_from_rest():
    """Group A wins every other market at price 0.10 (lift 5); the rest win as priced (lift 1)."""
    hot, cold = _sample(200, 2, "h"), _sample(800, 10, "c")
    boot = MarketBootstrap([(list(hot) + list(cold), 1.0)], reps=500, seed=1)
    a, whole = boot.totals([hot]), boot.totals([hot | cold])
    lo, hi = lift_interval(a)
    assert lo < 5 < hi
    t = ratio_test(a, subtract(whole, a))
    assert t["interval"][0] > 1
    assert t["p"] < 0.01


def test_known_negative_group_does_not_differ():
    """Both halves win as priced: the ratio's interval covers 1 and p is not small."""
    x, y = _sample(500, 10, "x"), _sample(500, 10, "y")
    boot = MarketBootstrap([(list(x) + list(y), 1.0)], reps=500, seed=2)
    t = ratio_test(boot.totals([x]), boot.totals([y]))
    lo, hi = t["interval"]
    assert lo < 1 < hi
    assert t["p"] > 0.2


def test_min_detectable_lift_shrinks_with_more_markets():
    small, large = _sample(100, 10, "s"), _sample(1600, 10, "l")
    mdl_small = min_detectable_lift(MarketBootstrap([(list(small), 1.0)], reps=400, seed=3).totals([small]))
    mdl_large = min_detectable_lift(MarketBootstrap([(list(large), 1.0)], reps=400, seed=3).totals([large]))
    assert mdl_small > mdl_large > 1
    # Spread scales like 1/sqrt(n): 16x the markets -> about a quarter of the log spread.
    assert mdl_large == pytest.approx(mdl_small**0.25, rel=0.25)
