from datetime import datetime, timedelta

import pytest

from oddly import db
from oddly.rules import RunWindow
from oddly.rules.fresh_wallet import FreshWalletConfig, FreshWalletSingleMarket, contiguous_months_until
from tests.rule_fixtures import NO, background, market, trade, wallet

M, OTHER = "0x" + "aa" * 32, "0x" + "bb" * 32
T0 = datetime(2025, 3, 1, 12)
CFG = dict(
    version="1.0", max_wallet_age_days=7, max_markets_traded=2, min_position_usdc=1000,
    min_size_vs_median=10, saturate_size_vs_median=100, min_market_trades=20,
)  # fmt: skip


def rule(**over):
    return FreshWalletSingleMarket(FreshWalletConfig(**{**CFG, **over}))


def full_history(con, *names):
    for n in names:
        db.record_coverage(con, "wallet", wallet(n), "data_api", datetime(1970, 1, 1), datetime(2026, 1, 1))


@pytest.fixture
def scenario(con):
    market(con, M, winner=0)
    market(con, OTHER, winner=0)
    background(con, M, T0 - timedelta(days=10))  # median trade 20 USDC
    for i in range(5):
        market(con, f"0x{i:064x}", winner=0)

    # Positive: brand-new wallet, one market, 3,000 USDC = 150x the median.
    trade(con, M, wallet("fresh"), T0, usdc=3000, price=0.3)
    # Negative: same buy, but the wallet has been trading for 60 days.
    trade(con, OTHER, wallet("old"), T0 - timedelta(days=60), usdc=50, price=0.5)
    trade(con, M, wallet("old"), T0, usdc=3000, price=0.3)
    # Negative: new, but active in 6 markets.
    for i in range(5):
        trade(con, f"0x{i:064x}", wallet("busy"), T0 - timedelta(days=1), usdc=50, price=0.5)
    trade(con, M, wallet("busy"), T0, usdc=3000, price=0.3)
    # Negative: new and focused, but only 150 USDC.
    trade(con, M, wallet("small"), T0, usdc=150, price=0.3)
    # Positive only without the history requirement: no coverage recorded.
    trade(con, M, wallet("unknown"), T0, usdc=3000, price=0.3, token=NO)

    full_history(con, "fresh", "old", "busy", "small")
    return con


def test_flags_only_the_fresh_focused_large_position(scenario):
    alerts = rule().run(scenario, RunWindow())
    assert [a.wallets for a in alerts] == [[wallet("fresh")]]
    a = alerts[0]
    assert a.rule_id == "fresh_wallet_single_market" and a.market_id == M
    assert a.score == 1.0  # size saturated (150x >= 100x), age 0, one market
    m = a.evidence["measured"]
    assert m["markets_traded"] == 1 and m["wallet_age_at_entry_days"] == 0
    assert m["size_vs_median"] == pytest.approx(150, rel=0.01)
    assert m["position_won"] is True and m["history_basis"] == "data_api wallet history"
    assert a.evidence["thresholds"]["max_wallet_age_days"] == 7
    assert [t["trade_id"] for t in a.evidence["trades"]] == a.trade_ids
    assert "150x the market's median trade" in a.evidence["summary"]


def test_incomplete_history_is_skipped_unless_allowed(scenario):
    alerts = rule(require_complete_history=False).run(scenario, RunWindow())
    flagged = {a.wallets[0]: a for a in alerts}
    assert set(flagged) == {wallet("fresh"), wallet("unknown")}
    m = flagged[wallet("unknown")].evidence["measured"]
    assert m["history_complete"] is False and m["position_won"] is False


def test_partial_scores_and_thresholds(scenario):
    alerts = rule(saturate_size_vs_median=1000, max_markets_traded=6).run(scenario, RunWindow())
    by_wallet = {a.wallets[0]: a for a in alerts}
    assert set(by_wallet) == {wallet("fresh"), wallet("busy")}
    f = by_wallet[wallet("fresh")].evidence["score_factors"]
    assert 0 < f["size"] < 1 and f["freshness"] == 1 and f["focus"] == 1
    b = by_wallet[wallet("busy")].evidence["score_factors"]
    assert b["focus"] == pytest.approx(1 / 6, abs=1e-3)


def test_window_and_market_filters(scenario):
    assert rule().run(scenario, RunWindow(start=T0 + timedelta(hours=1))) == []
    assert rule().run(scenario, RunWindow(condition_ids=(OTHER,))) == []
    assert len(rule().run(scenario, RunWindow(condition_ids=(M,)))) == 1


def test_alert_ids_are_deterministic(scenario):
    a, b = rule().run(scenario, RunWindow()), rule().run(scenario, RunWindow())
    assert [x.alert_id for x in a] == [x.alert_id for x in b]
    assert rule(version="1.1").run(scenario, RunWindow())[0].alert_id != a[0].alert_id


def test_backfill_month_coverage_must_be_contiguous(con):
    for key in ("2022-11", "2022-12", "2023-02"):
        y, m = map(int, key.split("-"))
        db.record_coverage(con, "month", key, "envio_backfill", datetime(y, m, 1), datetime(y, m, 28))
    assert contiguous_months_until(con, "2022-11") == datetime(2022, 12, 28)  # gap in 2023-01
    assert contiguous_months_until(con, "2023-05") is None


def test_backfill_history_counts_as_complete(con):
    market(con, M, winner=0)
    background(con, M, datetime(2022, 11, 2))
    trade(con, M, wallet("fresh"), datetime(2022, 11, 20), usdc=3000, price=0.3)
    db.record_coverage(con, "month", "2022-11", "envio_backfill", datetime(2022, 11, 1), datetime(2022, 12, 1))
    alerts = rule().run(con, RunWindow())
    assert len(alerts) == 1
    assert alerts[0].evidence["measured"]["history_basis"] == "backfill months from 2022-11"


def test_history_candidates_are_a_superset_of_what_the_rule_flags(scenario):
    # Before any coverage: everyone that still looks new and focused.
    scenario.execute("DELETE FROM ingest_coverage WHERE scope = 'wallet'")
    r = rule()
    cands = r.history_candidates(scenario, M)
    assert set(cands) == {wallet("fresh"), wallet("unknown")}  # old, busy and small can never qualify
    # Load "full history": unknown turns out to have traded long before.
    trade(scenario, OTHER, wallet("unknown"), T0 - timedelta(days=90), usdc=20, price=0.5)
    full_history(scenario, "fresh", "unknown")
    flagged = {a.wallets[0] for a in r.run(scenario, RunWindow())}
    assert flagged == {wallet("fresh")} and flagged <= set(cands)
    # Wallets whose history is already complete are not asked for again.
    assert r.history_candidates(scenario, M) == []


def test_rule_weight_scales_the_score_only(scenario):
    full = rule().run(scenario, RunWindow())[0]
    low = rule(rule_weight=0.25).run(scenario, RunWindow())[0]
    assert low.score == pytest.approx(0.25 * full.score)
    assert low.evidence["rule_weight"] == 0.25 and low.evidence["score_factors"] == full.evidence["score_factors"]
    with pytest.raises(ValueError):
        rule(rule_weight=0)


def test_shipped_config_weights_rule1_low():
    from oddly.rules import load_rules

    r1 = next(r for r in load_rules().rules if r.rule_id == "fresh_wallet_single_market")
    assert r1.config.rule_weight == 0.25
