import json
from datetime import datetime

import pytest

import oddly.live as live
from oddly.backtest.frame import FrameConfig
from oddly.backtest.surprises import Surprise
from oddly.rules import load_rules

NOW = datetime(2026, 12, 15, 6)
CFG = FrameConfig(min_volume_shares=1000, exclude_question_patterns=[r"\bup or down\b"])


def row(n, *, end="2026-12-14T12:00:00Z", vol=5000, prices=("1", "0"), question="Will it happen?", **extra):
    return {
        "conditionId": "0x" + f"{n:x}".rjust(64, "0"), "question": question, "slug": f"m-{n}",
        "outcomes": '["Yes", "No"]', "outcomePrices": json.dumps(list(prices)),
        "clobTokenIds": json.dumps([f"{n}1", f"{n}2"]), "closed": True, "volumeNum": vol, "endDate": end,
        **extra,
    }  # fmt: skip


class FakeGamma:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def iter_markets(self, **kw):
        self.calls.append(kw)
        yield from self.rows


@pytest.fixture
def fakes(monkeypatch):
    calls = {"scanned": [], "markets": [], "trades": []}

    def scan(rows, data_api, **kw):
        for r in rows:
            calls["scanned"].append(r["conditionId"])
            n = int(r["conditionId"], 16)
            yield r, (Surprise(r["conditionId"], r["question"], "Yes", NOW, "price", 0.05, 0.1, 1.0) if n % 2 else None)

    monkeypatch.setattr(live, "scan_markets", scan)
    monkeypatch.setattr(live, "ingest_markets", lambda con, g, d, ids: calls["markets"].append(list(ids)) or len(ids))
    monkeypatch.setattr(live, "ingest_market_trades", lambda con, d, cid: calls["trades"].append(cid) or (0, 0))
    return calls


def test_live_screens_frame_markets_once_and_loads_only_surprises(con, fakes):
    rows = [
        row(1), row(2), row(3),
        row(4, vol=10),                                  # below the volume floor
        row(5, question="Bitcoin up or down today?"),    # recurring price series
        row(6, prices=("0.5", "0.5")),                   # closed, not resolved yet
        row(7, end="2026-11-01T00:00:00Z"),              # outside the window
        row(1),                                          # listed twice
    ]  # fmt: skip
    gamma, loaded = FakeGamma(rows), load_rules()
    r = live.run_live(con, gamma, None, loaded, CFG, now=NOW, days=7)

    assert gamma.calls[0]["refresh"] is True and gamma.calls[0]["end_date_min"] == "2026-12-08"
    assert gamma.calls[0]["volume_num_min"] == CFG.min_volume_shares
    assert (r.listed, r.in_frame, r.scanned) == (8, 3, 3)
    assert r.surprises == [row(1)["conditionId"], row(3)["conditionId"]]
    assert fakes["markets"] == [r.surprises] and fakes["trades"] == r.surprises
    assert r.run is not None and r.run.config_hash == loaded.config_hash
    assert r.skipped == {"volume below minimum": 1, "excluded: question": 1,
                         "not a resolved binary market": 1, "end date outside range": 1}  # fmt: skip
    kinds = dict(con.execute("SELECT key, source FROM ingest_coverage WHERE scope = 'live_scan'").fetchall())
    assert kinds == {row(1)["conditionId"]: "surprise", row(2)["conditionId"]: "no surprise",
                     row(3)["conditionId"]: "surprise"}  # fmt: skip

    # The next run screens nothing twice; a newly resolved market is picked up.
    r2 = live.run_live(con, FakeGamma([*rows, row(9)]), None, loaded, CFG, now=NOW, days=7)
    assert (r2.already_scanned, r2.scanned, r2.surprises) == (3, 1, [row(9)["conditionId"]])
    assert fakes["scanned"].count(row(1)["conditionId"]) == 1


def test_live_needs_rule2(con, fakes, tmp_path):
    import yaml

    from oddly.rules import DEFAULT_RULES

    spec = yaml.safe_load(DEFAULT_RULES.read_text())
    spec["rules"]["pre_resolution_concentration"]["enabled"] = False
    (tmp_path / "r.yaml").write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="rule 2"):
        live.run_live(con, FakeGamma([]), None, load_rules(tmp_path / "r.yaml"), CFG, now=NOW)


def test_story_template_is_filled(con, fakes):
    import yaml

    from oddly.live import fill_story, live_numbers

    r = live.run_live(con, FakeGamma([row(1), row(2)]), None, load_rules(), CFG, now=NOW, days=3)
    values = live_numbers(con, r.run, days=3, now=NOW)
    assert values["screened"] == "2" and values["surprises"] == "1" and values["updated"] == "2026-12-15 06:00"
    story = fill_story(yaml.safe_load(open("docs/demo/live.yaml")), values)
    text = yaml.safe_dump(story)
    assert "{" not in text.replace("{value", "")  # every placeholder filled
    assert "3 days" in text and "insider" not in text.lower()
    assert fill_story({"a": ["{x} {nope}"]}, {"x": "1"}) == {"a": ["1 {nope}"]}
