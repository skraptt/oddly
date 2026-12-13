import itertools
import math
from datetime import datetime, timedelta

import pytest

from oddly import db
from oddly.rules import RunWindow
from oddly.rules.improbable_accuracy import ImprobableAccuracy, ImprobableAccuracyConfig, tail_probability
from tests.rule_fixtures import NO, market, trade, wallet

T0 = datetime(2025, 1, 1)
CFG = dict(
    version="1.0", max_entry_price=0.35, min_position_usdc=100, min_held_fraction=0.5,
    min_positions=5, min_wins=3, min_lift=2.0, saturate_lift=6.0,
    max_p_value=1e-3, saturate_p_value=1e-8, saturate_won_usdc=50000,
)  # fmt: skip
MKTS = [f"0x{i + 1:064x}" for i in range(6)]
# "Yes" wins in markets 0-4, "No" in market 5.
WINNERS = [0, 0, 0, 0, 0, 1]


def rule(**over):
    return ImprobableAccuracy(ImprobableAccuracyConfig(**{**CFG, **over}))


def full_history(con, *names):
    for n in names:
        db.record_coverage(con, "wallet", wallet(n), "data_api", datetime(1970, 1, 1), datetime(2026, 1, 1))


def buy_yes_everywhere(con, name, price, *, sell=False, markets=MKTS):
    for i, m in enumerate(markets):
        ts = T0 + timedelta(days=10 * i)
        trade(con, m, wallet(name), ts, usdc=200, price=price)
        if sell:
            trade(con, m, wallet(name), ts + timedelta(hours=1), usdc=200, price=price, side="SELL")


@pytest.fixture
def scenario(con):
    for m, w in zip(MKTS, WINNERS, strict=True):
        market(con, m, winner=w, resolved_at=T0 + timedelta(days=100))
    # Positive: Yes at 0.10 in all six markets; 5 of 6 win (0.6 expected).
    buy_yes_everywhere(con, "sharp", 0.10)
    # Negative: the same long shots, but sold straight back.
    buy_yes_everywhere(con, "flipper", 0.10, sell=True)
    # Negative: positions at 0.30 win 5 of 6 (1.8 expected): lift 2.8, but p = 0.01.
    buy_yes_everywhere(con, "fav", 0.30)
    # Negative: 0.10 long shots that mostly lost (bought No; it won only once).
    for i, m in enumerate(MKTS):
        trade(con, m, wallet("unlucky"), T0 + timedelta(days=10 * i), usdc=200, price=0.10, token=NO)
    # Positive only without the history requirement.
    buy_yes_everywhere(con, "nohist", 0.10)
    full_history(con, "sharp", "flipper", "fav", "unlucky")
    return con


def brute_force_tail(probs, k):
    total = 0.0
    for outcome in itertools.product([0, 1], repeat=len(probs)):
        if sum(outcome) >= k:
            total += math.prod(p if o else 1 - p for p, o in zip(probs, outcome, strict=True))
    return total


@pytest.mark.parametrize("k", range(0, 7))
def test_tail_probability_matches_brute_force(k):
    probs = [0.05, 0.1, 0.2, 0.33, 0.5, 0.9]
    assert tail_probability(probs, k) == pytest.approx(brute_force_tail(probs, k), rel=1e-12, abs=1e-15)


def test_flags_only_the_wallet_that_beat_its_prices(scenario):
    alerts = rule().run(scenario, RunWindow())
    assert [a.wallets for a in alerts] == [[wallet("sharp")]]
    a = alerts[0]
    m = a.evidence["measured"]
    assert (m["positions"], m["wins"], m["expected_wins"]) == (6, 5, 0.6)
    assert m["p_value"] == pytest.approx(brute_force_tail([0.1] * 6, 5))
    assert m["wallets_tested"] == 3  # sharp, fav and unlucky; flipper holds nothing, nohist lacks history
    assert a.market_id == MKTS[4]  # most recent winning position
    assert len(a.evidence["positions"]) == 6 and len(a.trade_ids) == 6
    assert "5 of 6 long-shot positions" in a.evidence["summary"] and "3 wallets tested" in a.evidence["summary"]
    f = a.evidence["score_factors"]
    assert all(0 <= v <= 1 for v in f.values())
    assert a.score == pytest.approx(sum(f.values()) / 3, abs=1e-4)


def test_fav_passes_with_a_looser_p_value(scenario):
    wallets = [a.wallets[0] for a in rule(max_p_value=0.05).run(scenario, RunWindow())]
    assert wallet("fav") in wallets and wallet("unlucky") not in wallets


def test_history_requirement(scenario):
    wallets = [a.wallets[0] for a in rule(require_complete_history=False).run(scenario, RunWindow())]
    assert set(wallets) == {wallet("sharp"), wallet("nohist")}


def test_too_few_positions(scenario):
    assert rule(min_positions=7).run(scenario, RunWindow()) == []


def test_window_needs_a_winning_buy_inside_it(scenario):
    # Only market 5 (a loss for "sharp") was bought in this window.
    w = RunWindow(start=T0 + timedelta(days=49), end=T0 + timedelta(days=51))
    assert rule().run(scenario, w) == []
    w = RunWindow(start=T0 + timedelta(days=39), end=T0 + timedelta(days=41))
    assert len(rule().run(scenario, w)) == 1


def test_unresolved_markets_do_not_count(scenario):
    scenario.execute("UPDATE markets SET winning_outcome_index = NULL WHERE condition_id = ?", [MKTS[0]])
    a = rule().run(scenario, RunWindow())[0]
    assert a.evidence["measured"]["positions"] == 5


def test_positions_in_unknown_markets_block_the_test(scenario):
    # A long shot in a market with no metadata: its outcome (maybe a loss) is unknown.
    trade(scenario, "0x" + "f0" * 32, wallet("sharp"), T0, usdc=200, price=0.1)
    assert rule().run(scenario, RunWindow()) == []
    a = rule(require_complete_history=False).run(scenario, RunWindow())
    sharp = next(x for x in a if x.wallets == [wallet("sharp")])
    assert sharp.evidence["measured"]["positions_in_markets_without_metadata"] == 1


def test_markets_missing_for_wallets(scenario):
    from oddly.ingest.pipeline import markets_missing_for_wallets

    trade(scenario, "0x" + "f0" * 32, wallet("sharp"), T0, usdc=200, price=0.1)
    assert markets_missing_for_wallets(scenario, [wallet("sharp"), wallet("fav")]) == ["0x" + "f0" * 32]
