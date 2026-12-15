from datetime import datetime, timedelta

import pytest
import yaml

from oddly.backtest import run_rules
from oddly.rules import DEFAULT_RULES, LoadedRules, RunWindow, load_rules
from oddly.rules.pre_resolution import PreResolutionConcentration, PreResolutionConfig
from oddly.scoring.market_risk import MarketRiskConfig, assess_markets
from tests.rule_fixtures import market, trade, wallet

CFG = MarketRiskConfig(
    version="t",
    default_score=0.5,
    categories=[
        {"name": "mentions", "score": 0.9, "patterns": [r'\bsays? "']},
        {"name": "sports", "score": 0.1, "patterns": [r"\bvs\.?\b", r"\bnba\b"]},
    ],
    overrides={"0xabc": {"score": 0.2, "reason": "public draw"}, "Some-Slug": {"score": 0.7, "reason": "x"}},
)


def test_first_matching_category_wins_and_is_explained():
    a = CFG.assess({"question": 'Will Trump say "NBA" at the rally?'})
    assert (a["score"], a["category"], a["source"]) == (0.9, "mentions", "category")
    assert a["field"] == "question" and a["matched_text"] == 'say "'


def test_slug_and_event_slug_are_searched():
    a = CFG.assess({"question": "Who wins?", "slug": "x", "event_slug": "nba-finals"})
    assert (a["category"], a["field"]) == ("sports", "event_slug")


def test_default_and_overrides():
    assert CFG.assess({"question": "Will it rain?"})["source"] == "default"
    o = CFG.assess({"condition_id": "0xABC", "question": "Lakers vs. Celtics"})
    assert (o["score"], o["source"], o["reason"]) == (0.2, "override", "public draw")
    assert CFG.assess({"slug": "some-slug"})["score"] == 0.7


def test_bad_patterns_and_scores_are_rejected():
    with pytest.raises(ValueError):
        MarketRiskConfig(version="t", default_score=0.5, categories=[{"name": "x", "score": 0.5, "patterns": ["("]}])
    with pytest.raises(ValueError):
        MarketRiskConfig(version="t", default_score=1.5)


@pytest.mark.parametrize(
    ("question", "category"),
    [
        ('Will Trump say "Border" 20 or more times during Pennsylvania rally?', "speaker_mentions"),
        ("Will Elon tweet 275-299 times?", "speaker_mentions"),
        ("Will Robert Francis Prevost be the next pope?", "appointments_and_departures"),
        ("Elise Stefanik confirmed as UN ambassador?", "appointments_and_departures"),
        ("Will $PENGU be the next coin listed on Robinhood?", "corporate_and_product"),
        ("Will JPMorgan Chase (JPM) beat quarterly earnings?", "corporate_and_product"),
        ("Will Lady Gaga win 3 Grammys?", "awards"),
        ("Will Biden pardon Adam Schiff?", "government_decisions"),
        ("Will Trump meet with Netanyahu by July 20, 2026?", "personal_actions"),
        ("Will Karen Bass win the 2026 Los Angeles Mayoral Election?", "elections_and_primaries"),
        ("Will Max Verstappen win the 2025 F1 Belgian Sprint Race?", "sports"),
        ("Timberwolves vs. Nuggets Series Winner", "sports"),
        ("Highest temperature in NYC on Friday?", "weather"),
        ("Will MrBeast's next video get between 25 and 30 million views on day 1?", "online_views_and_rankings"),
        ("Will annual inflation increase by 2.4% or less in March?", "prices_and_published_data"),
    ],
)
def test_shipped_categories(question, category):
    assert load_rules().market_risk.assess({"question": question})["category"] == category


def test_shipped_config_has_a_risk_section_and_unknown_sections_fail(tmp_path):
    assert load_rules().market_risk is not None
    spec = yaml.safe_load(DEFAULT_RULES.read_text())
    spec["typo"] = {}
    (tmp_path / "r.yaml").write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="unknown sections"):
        load_rules(tmp_path / "r.yaml")


M = "0x" + "cc" * 32
R = datetime(2025, 6, 10, 18)


def test_runner_multiplies_by_market_risk(con):
    market(con, M, winner=0, resolved_at=R, question="Lakers vs. Celtics")
    trade(con, M, wallet("w1"), R - timedelta(hours=5), usdc=2000, price=0.05)
    r2 = PreResolutionConcentration(PreResolutionConfig(
        version="1", max_entry_price=0.2, window_hours=48, min_position_usdc=500, saturate_position_usdc=25000,
    ))  # fmt: skip
    plain = run_rules(con, LoadedRules([r2], "a"), RunWindow()).alerts[0]
    scored = run_rules(con, LoadedRules([r2], "b", CFG), RunWindow()).alerts[0]
    assert plain.alert_id == scored.alert_id
    assert scored.evidence["anomaly_score"] == plain.score
    assert scored.evidence["market_risk"]["category"] == "sports"
    assert scored.score == pytest.approx(round(plain.score * 0.1, 4))


def test_assess_markets_defaults_unknown_ids(con):
    market(con, M, winner=0, question="Lakers vs. Celtics")
    out = assess_markets(con, CFG, [M, "0xunknown"])
    assert out[M]["category"] == "sports" and out["0xunknown"]["source"] == "default"


@pytest.mark.parametrize(
    ("question", "category"),
    [  # v1.1 additions
        ("Will Jim Chalmers be the next Prime Minister of Australia after the 2025 election?", "election_outcomes"),
        ("Will Donald J. Trump win the 2024 Republican presidential nomination?", "election_outcomes"),
        ("Will Fernando Mendoza be the first pick of the 2026 NFL Draft?", "team_decisions"),
        ("Will James Harden get traded to Cleveland Cavaliers?", "team_decisions"),
        ("Will Jalen Williams win 2024-25 NBA Defensive Player of the Year?", "awards"),
        ("Maduro out by January 31, 2026?", "appointments_and_departures"),
        ("Will Strategy purchase Bitcoin Feb 25-Mar 3?", "corporate_and_product"),
        ("Will Axiom be accused of insider trading?", "personal_actions"),
        ("Trump convicted of another felony before election?", "government_decisions"),
        ("Will Mirra Andreeva win Wimbledon 2025?", "sports"),
        ("Will crude oil hit $100 in 2023?", "prices_and_published_data"),
        ("Will South Korea be knocked out in the group stage?", "sports"),
    ],
)
def test_v11_categories(question, category):
    assert load_rules().market_risk.assess({"question": question})["category"] == category
