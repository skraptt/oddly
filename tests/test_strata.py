from datetime import datetime, timedelta

import pytest
import yaml

from oddly import db
from oddly.backtest.strata import (
    Stratum,
    build_strata_report,
    late_longshot_positions,
    parse_share,
    render_strata_markdown,
)
from oddly.rules import DEFAULT_RULES, load_rules
from tests.rule_fixtures import NO, market, trade, wallet

R = datetime(2025, 6, 10, 18)
S1, C1, C2 = ("0x" + c * 64 for c in "abc")
h = lambda n: R - timedelta(hours=n)  # noqa: E731


@pytest.fixture
def loaded(tmp_path):
    """Repo rules, rule 2 timed at resolved_at so the fixtures need no price run."""
    spec = yaml.safe_load(DEFAULT_RULES.read_text())
    spec["rules"]["pre_resolution_concentration"]["deciding_time_method"] = "resolved_at"
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(spec))
    return load_rules(path)


@pytest.fixture
def strata():
    surprise, control = db.connect(":memory:"), db.connect(":memory:")
    # Surprise stratum, one market: "Yes" won.
    market(surprise, S1, winner=0, resolved_at=R)
    trade(surprise, S1, wallet("w1"), h(2), usdc=2000, price=0.05)            # late long shot, won
    trade(surprise, S1, wallet("w9"), h(3), usdc=100, price=0.05)             # too small, but counts as flow
    trade(surprise, S1, wallet("w2"), h(30), usdc=1000, price=0.10, token=NO)  # late long shot, lost
    trade(surprise, S1, wallet("w3"), h(80), usdc=1000, price=0.10)           # outside the window
    # Control stratum, two markets; only one has a late long shot (lost).
    market(control, C1, winner=0, resolved_at=R)
    market(control, C2, winner=1, resolved_at=R)
    trade(control, C1, wallet("w2"), h(5), usdc=1000, price=0.10, token=NO)
    trade(control, C2, wallet("w4"), h(5), usdc=1000, price=0.60, token=NO)   # favourite, not a long shot
    yield [Stratum("surprise", surprise, 0.1), Stratum("control", control, 0.9)]
    surprise.close()
    control.close()


def test_parse_share():
    assert parse_share("91/3000") == pytest.approx(0.030333, abs=1e-6)
    assert parse_share("0.5") == 0.5
    for bad in ("0", "3/2", "-0.1"):
        with pytest.raises(ValueError):
            parse_share(bad)


def test_late_longshot_positions_match_rule2_baseline(strata, loaded):
    rows = late_longshot_positions(strata[0].con, loaded)
    by_wallet = {r["wallet"]: r for r in rows}
    assert set(by_wallet) == {wallet("w1"), wallet("w2")}
    w1 = by_wallet[wallet("w1")]
    assert w1["won"] and w1["usdc"] == pytest.approx(2000) and w1["hours_before"] == pytest.approx(2)
    assert w1["flow_share"] == pytest.approx(2000 / 2100)
    assert not w1["history_complete"]
    assert not by_wallet[wallet("w2")]["won"]


def test_weighted_estimate_and_buckets(strata, loaded):
    r = build_strata_report(strata, loaded, reps=200, seed=1)
    assert [s["resolved_markets"] for s in r["strata"]] == [1, 2]
    o = r["late_longshots"]["overall"]
    # Weights: surprise 0.1 / 1 market, control 0.9 / 2 markets.
    assert (o["positions"], o["wins"]) == (3, 1)
    assert o["positions_per_market"] == pytest.approx(0.1 * 2 + 0.45)
    assert o["lift"] == pytest.approx(0.1 / (0.1 * (0.05 + 0.10) + 0.45 * 0.10))
    lo, hi = o["lift_90"]
    assert lo <= o["lift"] <= hi

    feats = r["late_longshots"]["features"]
    timing = {b["bucket"]: (b["positions"], b["wins"]) for b in feats["timing"]["buckets"]}
    assert timing == {"1-6h": (2, 1), "24-48h": (1, 0)}
    repeat = {b["bucket"]: b["positions"] for b in feats["repeat"]["buckets"]}
    assert repeat == {"none": 1, "elsewhere, none won": 2}  # w2 holds one in each stratum
    wallet_hist = {b["bucket"] for b in feats["wallet"]["buckets"]}
    assert wallet_hist == {"history not loaded"}

    # Rule 2's flagged group is the winning side only; its weighted count is w1 alone.
    cal = r["calibration"]["pre_resolution_concentration"]
    assert (cal["flagged"]["positions"], cal["flagged"]["wins"]) == (1, 1)
    assert cal["baseline"]["positions"] == 3

    md = render_strata_markdown(r)
    assert "winning vs losing" in md and "requires" in md and "insider" not in md.lower()


def test_bootstrap_is_reproducible(strata, loaded):
    a = build_strata_report(strata, loaded, reps=100, seed=3)["late_longshots"]["overall"]["lift_90"]
    b = build_strata_report(strata, loaded, reps=100, seed=3)["late_longshots"]["overall"]["lift_90"]
    assert a == b


def test_report_tests_buckets_and_rules(strata, loaded):
    r = build_strata_report(strata, loaded, reps=200, seed=1)
    ll = r["late_longshots"]
    # Every bucket that has a rest gets a vs-rest test; a bucket holding everything does not.
    for f in ll["features"].values():
        for b in f["buckets"]:
            if b["positions"] == ll["overall"]["positions"]:
                assert b["vs_rest"] is None
            else:
                assert set(b["vs_rest"]) >= {"ratio", "ratio_90", "p", "p_holm"}
    assert ll["holding_after_correction"] <= ll["comparisons"]

    cal = r["calibration"]["pre_resolution_concentration"]
    assert cal["flagged_vs_baseline"] is None and "by construction" in cal["test_note"]
    assert r["bootstrap"]["unit"].startswith("market")

    md = render_strata_markdown(r)
    assert "p (Holm)" in md and "Detectable" in md and "by construction" in md


def test_positions_carry_market_risk_tier(strata, loaded):
    from oddly.backtest.strata import risk_tier

    assert [risk_tier(x) for x in (None, 0.1, 0.3, 0.5, 0.7, 0.9)] == [
        "not scored", "low (< 0.3)", "middle (0.3-0.7)", "middle (0.3-0.7)", "high (>= 0.7)", "high (>= 0.7)",
    ]  # fmt: skip
    r = build_strata_report(strata, loaded, reps=50, seed=1)
    assert all(p["market_risk"] is not None for s in strata for p in s.positions)
    buckets = r["late_longshots"]["features"]["market_risk"]["buckets"]
    assert sum(b["positions"] for b in buckets) == r["late_longshots"]["overall"]["positions"]
    assert "not scored" not in {b["bucket"] for b in buckets}


def test_stratum_restricted_to_market_subset(strata, loaded):
    strata[1].only_markets = [C2.upper()]  # case-insensitive; C1 (with the late long shot) left out
    r = build_strata_report(strata, loaded, reps=50, seed=1)
    control = r["strata"][1]
    assert (control["resolved_markets"], control["late_longshot_positions"], control["market_subset"]) == (1, 0, True)
    assert strata[1].weight == pytest.approx(0.9 / 1)
    assert r["late_longshots"]["overall"]["positions"] == 2  # the surprise stratum's two


def test_bootstrap_rejects_positions_outside_the_stratum():
    from oddly.backtest.stats import MarketBootstrap

    with pytest.raises(ValueError):
        MarketBootstrap([([S1], 1.0)], reps=5).totals([{C1: (1.0, 0.1)}])
