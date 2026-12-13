from datetime import datetime, timedelta

import pytest

from oddly.rules import RunWindow
from oddly.rules.coordinated import CoordinatedConfig, CoordinatedWallets
from tests.rule_fixtures import NO, market, trade, wallet

CFG = dict(
    version="1.0", max_gap_seconds=60, min_trade_usdc=100, min_shared_markets=3,
    saturate_shared_markets=10, min_overlap_share=0.5, saturate_group_usdc=50000,
)  # fmt: skip
MKTS = [f"0x{i + 1:064x}" for i in range(12)]
T0 = datetime(2025, 5, 1, 12)


def rule(**over):
    return CoordinatedWallets(CoordinatedConfig(**{**CFG, **over}))


@pytest.fixture
def scenario(con):
    for m in MKTS:
        market(con, m, winner=0)
    for i, m in enumerate(MKTS[:4]):
        t = T0 + timedelta(days=i)
        # Positive: a, b and c buy Yes within seconds of each other in markets 0-3.
        trade(con, m, wallet("a"), t, usdc=500, price=0.3)
        trade(con, m, wallet("b"), t + timedelta(seconds=10), usdc=400, price=0.3)
        trade(con, m, wallet("c"), t + timedelta(seconds=20), usdc=300, price=0.3)
        # Negative: d buys the other outcome at the same moment.
        trade(con, m, wallet("d"), t + timedelta(seconds=5), usdc=500, price=0.7, token=NO)
        # Negative: e buys Yes too, but 10 minutes later.
        trade(con, m, wallet("e"), t + timedelta(minutes=10), usdc=500, price=0.3)
        # Negative: small buys.
        trade(con, m, wallet("tiny"), t + timedelta(seconds=3), usdc=20, price=0.3)
        # Negative: makers on the other side of a's order.
        trade(con, m, wallet("mk1"), t, usdc=500, price=0.3, role="maker")
        trade(con, m, wallet("mk2"), t, usdc=500, price=0.3, role="maker")
    # Negative: "bot" co-enters in markets 0-3 but trades in 12 (overlap 4/12).
    for i, m in enumerate(MKTS):
        trade(con, m, wallet("bot"), T0 + timedelta(days=i, seconds=30), usdc=200, price=0.3)
    return con


def test_flags_the_group_that_keeps_entering_together(scenario):
    alerts = rule().run(scenario, RunWindow())
    assert [a.wallets for a in alerts] == [sorted([wallet("a"), wallet("b"), wallet("c")])]
    a = alerts[0]
    m = a.evidence["measured"]
    assert m["shared_markets"] == 4 and m["funding_checked"] is False
    assert m["median_gap_seconds"] == 10
    assert a.market_id == MKTS[3]
    assert len(a.evidence["pairs"]) == 3
    assert all(p["overlap_share"] == 1 for p in a.evidence["pairs"])
    assert len(a.trade_ids) == 12  # 3 wallets x 4 markets
    assert "Shared funding was not checked" in a.evidence["summary"]
    f = a.evidence["score_factors"]
    assert f["overlap"] == 1 and f["tightness"] == pytest.approx(1 - 10 / 60, abs=1e-4)
    assert a.score == pytest.approx(sum(f.values()) / 4, abs=1e-4)


def test_overlap_share_filters_wallets_that_are_everywhere(scenario):
    loose = {w for a in rule(min_overlap_share=0.3).run(scenario, RunWindow()) for w in a.wallets}
    assert wallet("bot") in loose  # 4 of its 12 markets
    tight = {w for a in rule(max_gap_seconds=15).run(scenario, RunWindow()) for w in a.wallets}
    assert tight == {wallet("a"), wallet("b"), wallet("c")}  # c pairs with b (10s), not a (20s)


def test_makers_count_when_taker_only_is_off(scenario):
    wallets = {w for a in rule(taker_only=False).run(scenario, RunWindow()) for w in a.wallets}
    assert {wallet("mk1"), wallet("mk2")} <= wallets


def test_too_few_shared_markets(scenario):
    assert rule(min_shared_markets=5).run(scenario, RunWindow()) == []


def test_window_needs_a_shared_entry_inside_it(scenario):
    assert rule().run(scenario, RunWindow(start=T0 + timedelta(days=20))) == []
    assert len(rule().run(scenario, RunWindow(start=T0 + timedelta(days=3)))) == 1


def test_backtest_report_handles_multi_market_alerts(scenario):
    from oddly.backtest import build_report, run_rules
    from oddly.rules import LoadedRules

    loaded = LoadedRules([rule()], "test")
    result = run_rules(scenario, loaded, RunWindow())
    report = build_report(scenario, loaded, result)
    top = report["top_markets"][0]
    assert top["condition_id"] == MKTS[3] and top["question"] == "Will it happen?"
    assert top["flagged_usdc"] == result.alerts[0].evidence["measured"]["group_usdc"]
