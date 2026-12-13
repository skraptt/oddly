import json

from oddly.backtest.frame import FrameConfig, build_frame, exclusion_reason, load_frame_config
from oddly.backtest.surprises import sample_controls

CFG = FrameConfig(
    min_volume_shares=1000,
    exclude_series_patterns=[r"up-or-down"],
    exclude_question_patterns=[r"\bbitcoin\b.*\babove\b"],
)


def row(n, *, end="2025-05-10T12:00:00Z", vol=5000, prices=("1", "0"), question="Will it happen?", **extra):
    return {
        "conditionId": "0x" + f"{n:x}".rjust(64, "0"), "question": question, "slug": f"m-{n}",
        "outcomes": '["Yes", "No"]', "outcomePrices": json.dumps(list(prices)),
        "clobTokenIds": json.dumps([f"{n}1", f"{n}2"]), "closed": True, "volumeNum": vol, "endDate": end,
        **extra,
    }  # fmt: skip


def test_exclusion_reasons():
    assert exclusion_reason(row(1, sportsMarketType="moneyline"), CFG) == "sports"
    assert exclusion_reason(row(1, gameStartTime="2025-05-10 18:00:00+00"), CFG) == "sports"
    assert exclusion_reason(row(1, events=[{"gameId": 42}]), CFG) == "sports"
    assert exclusion_reason(row(1, events=[{"seriesSlug": "btc-up-or-down-15m"}]), CFG) == "series"
    assert exclusion_reason(row(1, question="Will Bitcoin be above $100k on May 10?"), CFG) == "question"
    assert exclusion_reason(row(1, question="Will the Fed cut rates?"), CFG) is None
    assert exclusion_reason(row(1, events=[{"seriesSlug": "fed-decisions"}]), CFG) is None
    assert exclusion_reason(row(1, sportsMarketType="moneyline"), CFG.model_copy(update={"exclude_sports": False})) is None


def test_build_frame_counts_every_drop():
    rows = [
        row(1),                                   # in
        row(2, end="2025-06-01T00:00:00Z"),       # outside the range (server filter not trusted)
        row(3, vol=10),                           # too small
        row(4, prices=("0.4", "0.6")),            # unresolved
        row(5, sportsMarketType="moneyline"),     # sports
        row(1),                                   # duplicate
        row(6, end="2025-05-31T23:00:00Z"),       # end_to is inclusive
    ]  # fmt: skip
    f = build_frame(rows, end_from="2025-05-01", end_to="2025-05-31", cfg=CFG)
    assert f.condition_ids == [row(1)["conditionId"], row(6)["conditionId"]]
    assert f.counts["in frame"] == 2
    assert f.counts["end date outside range"] == 1 and f.counts["volume below minimum"] == 1
    assert f.counts["not a resolved binary market"] == 1 and f.counts["excluded: sports"] == 1
    assert f.counts["listed"] == 6  # the repeated row is counted once


def test_sample_is_seeded():
    ids = [row(i)["conditionId"] for i in range(1, 40)]
    assert sample_controls(ids, 5, 1) == sample_controls(ids[::-1], 5, 1)


def test_repo_frame_config_loads():
    cfg, text = load_frame_config()
    assert cfg.exclude_sports and cfg.exclude_series_patterns and "min_volume_shares" in text


def test_listing_stops_once_rows_are_created_past_the_range():
    def rows():
        yield row(1, createdAt="2025-04-01")
        yield row(2, createdAt="2025-06-02", end="2025-06-09T00:00:00Z")  # created after the range...
        yield row(3, createdAt="2025-05-20")                      # ...but the run is broken: keep going
        for n in range(10, 13):
            yield row(n, createdAt="2025-06-03", end="2025-06-10T00:00:00Z")
        raise AssertionError("listing should have stopped")

    f = build_frame(rows(), end_from="2025-05-01", end_to="2025-05-31", cfg=CFG, stop_after_created_past=3)
    assert f.condition_ids == [row(1)["conditionId"], row(3)["conditionId"]]
    assert f.counts["stopped: listing past the range"] == 1


def test_cached_listing_and_repeated_passes_count_once(tmp_path):
    from oddly.backtest.frame import cached_listing
    from oddly.ingest.cache import RawCache

    cache = RawCache(tmp_path)
    url = "https://gamma.test/markets/keyset"
    a = [dict(row(1), id="1"), dict(row(2), id="2")]
    cache.put(url, {"after_cursor": "x"}, {"markets": a, "next_cursor": "y"})
    cache.put(url, {"after_cursor": "z"}, {"markets": [a[1], dict(row(3), id="3")]})  # second pass overlaps
    rows = list(cached_listing(tmp_path, "https://gamma.test"))
    assert len(rows) == 4
    f = build_frame(rows, end_from="2025-05-01", end_to="2025-05-31", cfg=CFG, stop_after_created_past=None)
    assert sorted(f.condition_ids) == sorted(row(n)["conditionId"] for n in (1, 2, 3))
    assert f.counts["listed"] == 3
