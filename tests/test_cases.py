import re
from datetime import datetime, timedelta

import pytest

from oddly import db
from oddly.backtest import run_rules
from oddly.backtest.cases import evaluate, load_cases, percentile, render_markdown
from oddly.rules import RunWindow, load_rules
from tests.rule_fixtures import market, trade, wallet

HIT, MISS, OTHER = "0x" + "a1" * 32, "0x" + "b2" * 32, "0x" + "c3" * 32
R = datetime(2025, 6, 10, 18)  # resolution; "Yes" won everywhere


def h(n):
    return R - timedelta(hours=n)


CASES = f"""
version: "test"
cases:
  - id: caught
    summary: a large late long shot on the winner
    reported: 2025-06-11
    markets: [{{condition_id: "{HIT}", outcome: "Yes"}}]
    sources: [https://example.com/a]
  - id: missed
    summary: the winner was bought, but not as a long shot
    reported: 2025-06-11
    markets: [{{condition_id: "{MISS}", outcome: "Yes"}}]
    sources: [https://example.com/b]
"""


@pytest.fixture
def setup(con, tmp_path):
    for cid in (HIT, MISS):
        market(con, cid, winner=0, resolved_at=R)
    # Caught: 20,000 USDC of Yes at 0.05, 5h before the outcome was known.
    trade(con, HIT, wallet("hit"), h(5), usdc=20000, price=0.05)
    # Missed: the same money at 0.40, above rule 2's 0.20 ceiling; plus a small long shot.
    trade(con, MISS, wallet("miss"), h(5), usdc=20000, price=0.40)
    trade(con, MISS, wallet("small"), h(3), usdc=100, price=0.10)
    loaded = load_rules(only=["pre_resolution_concentration"])
    run = run_rules(con, loaded, RunWindow())
    # A reference database with one weaker alert.
    ref = db.connect(":memory:")
    market(ref, OTHER, winner=0, resolved_at=R)
    trade(ref, OTHER, wallet("ref"), h(5), usdc=600, price=0.15)
    run_rules(ref, loaded, RunWindow())
    path = tmp_path / "cases.yaml"
    path.write_text(CASES)
    yield con, loaded, load_cases(path), run.run_id, ref
    ref.close()


def test_reports_which_cases_the_rules_flag(setup):
    con, loaded, cases, run_id, ref = setup
    rep = evaluate(con, loaded, cases, run_id, [("ref", ref)])
    assert rep["cases_flagged"] == 1
    caught, missed = (c["markets"][0] for c in rep["cases"])
    assert caught["alerts_on_outcome"] == {"pre_resolution_concentration": 1}
    assert caught["best_by_rule"]["pre_resolution_concentration"]["percentile"] == 100.0  # above the reference alert
    assert missed["best_score"] is None and missed["alerts_in_market"] == 0


def test_explains_a_miss_by_entry_price(setup):
    con, loaded, cases, run_id, ref = setup
    rep = evaluate(con, loaded, cases, run_id, [("ref", ref)])
    r2 = rep["cases"][1]["markets"][0]["rule2"]
    buckets = {b["price"]: b for b in r2["buys_by_price"]}
    assert buckets["0.20-0.50"]["usdc"] == 20000 and buckets["0.20-0.50"]["wallets"] == 1
    assert buckets["0.05-0.20"]["usdc"] == 100  # a long shot, but below min_position_usdc
    assert r2["deciding_time_source"] == "resolved_at"


def test_report_never_lists_wallets(setup):
    con, loaded, cases, run_id, ref = setup
    text = render_markdown(evaluate(con, loaded, cases, run_id, [("ref", ref)]), "disclaimer")
    assert not re.search(r"0x[0-9a-fA-F]{40}\b(?![0-9a-fA-F])", text)
    assert "1 of 2 cases" in text and "insider" not in text.lower()


def test_percentile_counts_ties_as_half():
    assert percentile(0.5, [0.1, 0.5, 0.9]) == 50.0
    assert percentile(0.5, []) is None
