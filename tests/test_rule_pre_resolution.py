from datetime import datetime, timedelta

import pytest

from pmad.rules import RunWindow
from pmad.rules.pre_resolution import PreResolutionConcentration, PreResolutionConfig
from tests.rule_fixtures import NO, market, trade, wallet

M, OPEN = "0x" + "cc" * 32, "0x" + "dd" * 32
R = datetime(2025, 6, 10, 18)  # resolution time; "Yes" won
CFG = dict(
    version="1.0", max_entry_price=0.20, window_hours=48,
    min_position_usdc=500, saturate_position_usdc=25000,
)  # fmt: skip


def rule(**over):
    return PreResolutionConcentration(PreResolutionConfig(**{**CFG, **over}))


@pytest.fixture
def scenario(con):
    market(con, M, winner=0, resolved_at=R)
    h = lambda n: R - timedelta(hours=n)  # noqa: E731
    # Positive: 2,000 USDC of the winner at 0.05, 10h and 5h before resolution.
    trade(con, M, wallet("w1"), h(10), usdc=1200, price=0.05)
    trade(con, M, wallet("w1"), h(5), usdc=800, price=0.05)
    trade(con, M, wallet("w2"), h(72), usdc=2000, price=0.05)            # outside the window
    trade(con, M, wallet("w3"), h(5), usdc=2000, price=0.05, token=NO)   # losing side
    trade(con, M, wallet("w4"), h(5), usdc=2000, price=0.50)             # not a long shot
    trade(con, M, wallet("w5"), R + timedelta(hours=1), usdc=2000, price=0.05)  # after resolution
    trade(con, M, wallet("w6"), h(5), usdc=100, price=0.05)              # too small
    trade(con, M, wallet("w7"), h(5), usdc=2000, price=0.05, side="SELL")  # a sale, not a buy
    return con


def test_flags_only_large_late_longshot_buys_that_won(scenario):
    alerts = rule().run(scenario, RunWindow())
    assert [a.wallets for a in alerts] == [[wallet("w1")]]
    a = alerts[0]
    assert len(a.trade_ids) == 2
    m = a.evidence["measured"]
    assert m["position_usdc"] == 2000 and m["avg_entry_price"] == 0.05
    assert m["payout_usdc"] == 40000 and m["profit_usdc"] == 38000
    assert (m["hours_before_first_buy"], m["hours_before_last_buy"]) == (10, 5)
    assert m["deciding_time_source"] == "resolved_at"
    f = a.evidence["score_factors"]
    assert f["price"] == pytest.approx(0.75) and f["timing"] == pytest.approx(1 - 5 / 48, abs=1e-4)
    assert 0 < f["size"] < 1
    assert a.score == pytest.approx(sum(f.values()) / 3, abs=1e-4)
    assert "that outcome won" in a.evidence["summary"]


def test_deciding_time_override_moves_the_window(scenario):
    # Outcome known 60h before formal resolution: w2's buy (72h before R) is now
    # 12h before the deciding time, and w1's buys come after it.
    alerts = rule(deciding_time_overrides={M: R - timedelta(hours=60)}).run(scenario, RunWindow())
    assert [a.wallets for a in alerts] == [[wallet("w2")]]
    assert alerts[0].evidence["measured"]["deciding_time_source"] == "config override"


def test_unresolved_time_uses_end_date_only_when_allowed(con):
    end = datetime(2025, 7, 1)
    market(con, OPEN, winner=0, resolved_at=None, end_date=end)
    trade(con, OPEN, wallet("w1"), end - timedelta(hours=3), usdc=1000, price=0.1)
    assert rule().run(con, RunWindow()) == []
    alerts = rule(use_end_date_if_unresolved=True).run(con, RunWindow())
    assert alerts[0].evidence["measured"]["deciding_time_source"].startswith("end_date")


def test_unresolved_markets_are_never_flagged(con):
    market(con, OPEN, winner=None, resolved_at=R)
    trade(con, OPEN, wallet("w1"), R - timedelta(hours=3), usdc=5000, price=0.05)
    assert rule().run(con, RunWindow()) == []


def test_matches_winning_token_when_outcome_index_missing(con):
    market(con, M, winner=0, resolved_at=R)
    trade(con, M, wallet("w1"), R - timedelta(hours=3), usdc=1000, price=0.1)
    con.execute("UPDATE trades SET outcome_index = NULL, outcome = NULL")
    assert len(rule().run(con, RunWindow())) == 1


def test_window_filters_on_deciding_time(scenario):
    assert rule().run(scenario, RunWindow(end=R)) == []
    assert len(rule().run(scenario, RunWindow(start=R - timedelta(days=1), end=R + timedelta(days=1)))) == 1
