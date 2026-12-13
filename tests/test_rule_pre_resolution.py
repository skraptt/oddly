from datetime import datetime, timedelta

import pytest

from oddly.rules import RunWindow
from oddly.rules.pre_resolution import PreResolutionConcentration, PreResolutionConfig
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


# --- price-implied deciding time ---------------------------------------------
#
# Market P: "Yes" wins. The outcome is announced at J (price jumps to ~0.97 and
# stays), but the market only resolves formally 72h later. One wallet buys
# 1,500 USDC of Yes at 0.06 five hours before the announcement.

P = "0x" + "ee" * 32
J = datetime(2025, 9, 1, 12)
RES = J + timedelta(hours=72)


@pytest.fixture
def announced(con):
    market(con, P, winner=0, resolved_at=RES)
    for i in range(10):  # long-shot price path before the announcement
        trade(con, P, wallet(f"p{i}"), J - timedelta(days=5, hours=-i), usdc=50, price=0.08)
    trade(con, P, wallet("early"), J - timedelta(hours=5), usdc=1500, price=0.06)
    for i in range(10):  # after the announcement: Yes ~0.97, No ~0.03
        trade(con, P, wallet(f"q{i}"), J + timedelta(hours=i * 6), usdc=200, price=0.97)
        trade(con, P, wallet(f"n{i}"), J + timedelta(hours=i * 6, minutes=30), usdc=20, price=0.03, token=NO)
    return con


def test_resolved_at_method_misses_buys_before_the_announcement(announced):
    # 77h before formal resolution: outside a 48h window counted from resolved_at.
    assert rule(deciding_time_method="resolved_at").run(announced, RunWindow()) == []


def test_price_method_anchors_on_the_announcement(announced):
    alerts = rule(deciding_time_method="price").run(announced, RunWindow())
    assert [a.wallets for a in alerts] == [[wallet("early")]]
    m = alerts[0].evidence["measured"]
    assert m["deciding_time"] == J
    assert m["deciding_time_source"].startswith("price: winner traded >= 0.9")
    assert m["resolved_at"] == RES
    assert m["hours_before_last_buy"] == 5
    assert "price: winner traded" in alerts[0].evidence["summary"]


def test_a_dip_below_the_threshold_moves_the_deciding_time_later(announced):
    # Doubt returns once (Yes trades at 0.60 on day 1): the final unbroken run
    # starts after it, so the buy is now 29.5h before the deciding time.
    trade(announced, P, wallet("dip"), J + timedelta(hours=24, minutes=10), usdc=100, price=0.60)
    alerts = rule(deciding_time_method="price").run(announced, RunWindow())
    m = alerts[0].evidence["measured"]
    assert m["deciding_time"] == J + timedelta(hours=24, minutes=30)  # next >= 0.9 trade (No @ 0.03)
    assert m["hours_before_last_buy"] == pytest.approx(29.5)


def test_dust_trades_do_not_move_the_deciding_time(announced):
    trade(announced, P, wallet("dust"), J + timedelta(hours=24, minutes=10), usdc=2, price=0.60)
    alerts = rule(deciding_time_method="price").run(announced, RunWindow())
    assert alerts[0].evidence["measured"]["deciding_time"] == J


def test_trades_after_resolution_are_ignored_for_the_price_path(announced):
    trade(announced, P, wallet("late"), RES + timedelta(hours=1), usdc=500, price=0.5)
    alerts = rule(deciding_time_method="price").run(announced, RunWindow())
    assert alerts[0].evidence["measured"]["deciding_time"] == J


def test_never_doubted_winner_cannot_be_flagged(con):
    market(con, P, winner=0, resolved_at=RES)
    trade(con, P, wallet("fav"), J, usdc=5000, price=0.95)
    trade(con, P, wallet("x"), J + timedelta(hours=1), usdc=1000, price=0.05, token=NO)
    assert rule(deciding_time_method="price").run(con, RunWindow()) == []


def test_override_beats_price(announced):
    alerts = rule(deciding_time_overrides={P: J - timedelta(hours=1)}).run(announced, RunWindow())
    m = alerts[0].evidence["measured"]
    assert m["deciding_time_source"] == "config override" and m["hours_before_last_buy"] == 4


def test_report_baseline_uses_the_same_deciding_time(announced):
    from oddly.backtest import build_report, run_rules
    from oddly.rules import LoadedRules

    r = rule(deciding_time_method="price")
    loaded = LoadedRules([r], "test")
    result = run_rules(announced, loaded, RunWindow())
    cal = build_report(announced, loaded, result)["calibration"]["pre_resolution_concentration"]
    assert cal["flagged"]["positions"] == 1
    assert cal["baseline"]["positions"] == 1 and cal["baseline"]["wins"] == 1
    assert "same deciding time (price)" in cal["baseline_label"]


# --- score weights and the repeat factor -------------------------------------

M2, M3 = "0x" + "a1" * 32, "0x" + "a2" * 32


def test_repeat_factor_counts_late_longshot_wins_in_other_markets(scenario):
    # w1 also won a late long shot in M2 and lost one in M3.
    market(scenario, M2, winner=0, resolved_at=R + timedelta(days=30))
    trade(scenario, M2, wallet("w1"), R + timedelta(days=30, hours=-3), usdc=600, price=0.1)
    market(scenario, M3, winner=1, resolved_at=R + timedelta(days=40))
    trade(scenario, M3, wallet("w1"), R + timedelta(days=40, hours=-3), usdc=600, price=0.15)
    weights = {"size": 1, "price": 1, "timing": 0, "repeat": 1}
    alerts = rule(score_weights=weights, repeat_saturate_wins=2).run(scenario, RunWindow(condition_ids=(M,)))
    a = alerts[0]
    f = a.evidence["score_factors"]
    assert f["repeat"] == pytest.approx((1 - 0.25) / 2)  # 1 win vs 0.1 + 0.15 expected, saturating at 2
    assert a.score == pytest.approx((f["size"] + f["price"] + f["repeat"]) / 3, abs=1e-4)
    assert {(h["condition_id"], h["won"]) for h in a.evidence["late_longshots_elsewhere"]} == {(M2, True), (M3, False)}
    assert "2 late long-shot position(s) in other loaded markets: 1 won, 0.2 expected" in a.evidence["summary"]


def test_no_history_gives_zero_repeat_and_timing_can_be_switched_off(scenario):
    a = rule(score_weights={"size": 1, "price": 1, "timing": 0, "repeat": 1}).run(scenario, RunWindow())[0]
    f = a.evidence["score_factors"]
    assert f["repeat"] == 0 and a.evidence["late_longshots_elsewhere"] == []
    assert a.score == pytest.approx((f["size"] + f["price"]) / 3, abs=1e-4)


def test_weights_must_not_all_be_zero():
    with pytest.raises(ValueError):
        rule(score_weights={"size": 0, "price": 0, "timing": 0, "repeat": 0})


# --- complete markets only ----------------------------------------------------


def test_markets_with_partial_trades_are_skipped(con):
    # The market holds only one wallet's trades (loaded with its history).
    market(con, M, winner=0, resolved_at=R, complete=False)
    trade(con, M, wallet("w1"), R - timedelta(hours=5), usdc=2000, price=0.05)
    assert rule().run(con, RunWindow()) == []
    assert len(rule(require_complete_market=False).run(con, RunWindow())) == 1


def test_backfill_months_make_a_market_complete(con):
    from oddly import db
    from oddly.rules.base import build_complete_markets

    market(con, M, winner=0, resolved_at=R, complete=False)
    con.execute("UPDATE markets SET created_at = ? WHERE condition_id = ?", [R - timedelta(days=20), M])
    trade(con, M, wallet("w1"), R - timedelta(hours=5), usdc=2000, price=0.05)
    y, m = 2022, 11
    while (y, m) <= (2025, 6):  # backfill covers 2022-11 .. 2025-06 without a gap
        nxt = (y + 1, 1) if m == 12 else (y, m + 1)
        db.record_coverage(con, "month", f"{y}-{m:02d}", "envio_backfill", datetime(y, m, 1), datetime(*nxt, 1))
        y, m = nxt
    table = build_complete_markets(con)
    assert con.execute(f"SELECT basis FROM {table}").fetchall() == [("backfill months from 2022-11",)]
    assert len(rule().run(con, RunWindow())) == 1
