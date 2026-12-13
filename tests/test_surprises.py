import json
from datetime import datetime, timedelta

import httpx
import pytest

from oddly.backtest.surprises import (
    PricePoint,
    assess,
    find_surprises,
    price_deciding_time,
    price_points,
    save_surprises,
)
from oddly.ingest.data_api import DataApiClient
from oddly.ingest.gamma import GammaClient
from oddly.ingest.http import CachedJsonClient

T0 = datetime(2025, 5, 1)


def series(*prices, step_h=12):
    return [PricePoint(T0 + timedelta(hours=i * step_h), p) for i, p in enumerate(prices)]


def test_settlement_point_is_dropped():
    raw = [
        {"timestamp": 1700000000, "price": 0.1, "resolution_seconds": 10800},
        {"timestamp": 1700043200, "price": 0.95, "resolution_seconds": 10800},
        {"timestamp": 1700050000, "price": 1.0, "resolution_seconds": 0},
    ]
    assert [p.price for p in price_points(raw)] == [0.1, 0.95]


def test_deciding_time_is_start_of_final_run_above_threshold():
    assert price_deciding_time(series(0.1, 0.95, 0.5, 0.92, 0.97), 0.9) == T0 + timedelta(hours=36)
    assert price_deciding_time(series(0.1, 0.5, 0.8), 0.9) is None
    assert price_deciding_time(series(0.95, 0.99), 0.9) == T0  # never in doubt
    assert price_deciding_time([], 0.9) is None


def test_assess_surprise_and_non_surprise():
    kw = dict(threshold=0.9, max_price=0.2, lookback_hours=48, fallback_time=None)
    # 0.08 within 48h before the jump at 72h: a surprise.
    d, src, low, start = assess(series(0.3, 0.25, 0.15, 0.08, 0.10, 0.10, 0.97, 0.99), **kw)
    assert d == T0 + timedelta(hours=72) and low == 0.08 and start == 0.15 and src.startswith("price")
    # Long shot only weeks earlier; 0.5 in the last 48h: not a surprise (low >= 0.2).
    _, _, low, _ = assess(series(0.05, 0.05, 0.5, 0.5, 0.5, 0.5, 0.5, 0.97, step_h=24), **kw)
    assert low == 0.5
    # Never in doubt: no price before the deciding time.
    assert assess(series(0.95, 0.99), **kw) is None


def test_assess_falls_back_to_resolved_at():
    pts = series(0.1, 0.1, 0.1, 0.1)
    res = T0 + timedelta(hours=40)
    d, src, low, _ = assess(pts, threshold=0.9, max_price=0.2, lookback_hours=48, fallback_time=res)
    assert (d, src, low) == (res, "resolved_at", 0.1)
    assert assess(pts, threshold=0.9, max_price=0.2, lookback_hours=48, fallback_time=None) is None


def test_sparse_series_uses_last_point_before_window():
    pts = [PricePoint(T0, 0.1), PricePoint(T0 + timedelta(days=10), 0.97)]
    _, _, low, start = assess(pts, threshold=0.9, max_price=0.2, lookback_hours=48, fallback_time=None)
    assert low == 0.1 and start == 0.1


def _gamma_market(cid, question, prices, tokens, volume=50000):
    return {
        "id": cid[-4:], "conditionId": cid, "question": question, "outcomes": '["Yes", "No"]',
        "outcomePrices": json.dumps(prices), "clobTokenIds": json.dumps(tokens), "closed": True,
        "volumeNum": volume, "closedTime": "2025-05-10 00:00:00+00",
    }  # fmt: skip


def _pts(prices, step=43200, start=1746057600):
    out = [{"timestamp": start + i * step, "price": p, "resolution_seconds": 10800} for i, p in enumerate(prices)]
    out.append({"timestamp": start + len(prices) * step, "price": 1.0, "resolution_seconds": 0})
    return out


@pytest.fixture
def fake(tmp_path):
    from oddly.ingest.cache import RawCache

    markets = [
        _gamma_market("0x" + "1" * 64, "Upset?", ["1", "0"], ["11", "12"]),           # surprise
        _gamma_market("0x" + "2" * 64, "Favourite?", ["0", "1"], ["21", "22"]),       # winner "No" never cheap
        _gamma_market("0x" + "3" * 64, "Open?", ["0.4", "0.6"], ["31", "32"]),        # not resolved: skipped
        _gamma_market("0x" + "4" * 64, "Tiny?", ["1", "0"], ["41", "42"], volume=10),  # below min volume
    ]
    histories = {
        "11": _pts([0.3, 0.2, 0.12, 0.06, 0.08, 0.97, 0.99]),
        "22": _pts([0.8, 0.85, 0.9, 0.95, 0.99]),
        "41": _pts([0.05, 0.05, 0.99]),
    }
    seen = []

    def handler(req: httpx.Request):
        seen.append(req.url.path)
        if req.url.path == "/markets/keyset":
            return httpx.Response(200, json={"markets": markets, "next_cursor": ""})
        if req.url.path == "/v2/prices-history":
            return httpx.Response(200, json={
                "data": histories[req.url.params["token_id"]],
                "pagination": {"has_more": False, "next_cursor": None},
            })  # fmt: skip
        return httpx.Response(404, json={})

    t = httpx.MockTransport(handler)
    cache = RawCache(tmp_path / "raw")
    g = GammaClient(CachedJsonClient("https://gamma.test", cache, transport=t, min_interval_seconds=0))
    d = DataApiClient(CachedJsonClient("https://data.test", cache, transport=t, min_interval_seconds=0))
    return g, d, seen


def test_find_surprises_end_to_end(fake, tmp_path):
    gamma, data_api, seen = fake
    results = list(find_surprises(
        gamma, data_api, end_date_min="2025-05-01", end_date_max="2025-05-31",
        max_price=0.2, lookback_hours=48, threshold=0.9, min_volume_shares=1000,
    ))  # fmt: skip
    assert len(results) == 2  # open market and tiny market are not scanned
    found = [s for _, s in results if s]
    assert [s.question for s in found] == ["Upset?"]
    s = found[0]
    assert s.winning_outcome == "Yes" and s.min_price_before == 0.06
    assert s.deciding_time == datetime(2025, 5, 3, 12)  # 6th point, the 0.97
    assert seen.count("/v2/prices-history") == 2

    save_surprises(tmp_path / "ids.txt", found)
    assert (tmp_path / "ids.txt").read_text() == "0x" + "1" * 64 + "\n"
    assert json.loads((tmp_path / "ids.txt.json").read_text())[0]["question"] == "Upset?"


def test_max_scan_limits_requests(fake):
    gamma, data_api, seen = fake
    list(find_surprises(
        gamma, data_api, end_date_min="2025-05-01", end_date_max="2025-05-31",
        max_price=0.2, lookback_hours=48, threshold=0.9, max_scan=1,
    ))  # fmt: skip
    assert seen.count("/v2/prices-history") == 1


def test_control_sample_is_reproducible_and_order_free(tmp_path):
    from oddly.backtest.surprises import sample_controls, save_controls

    ids = [f"0x{i:064x}" for i in range(50)]
    a = sample_controls(ids, 10, seed=7)
    assert a == sample_controls(list(reversed(ids)), 10, seed=7)
    assert len(a) == 10 and set(a) <= set(ids)
    assert a != sample_controls(ids, 10, seed=8)
    assert sample_controls(ids[:3], 10, seed=7) == sorted(ids[:3])
    out = tmp_path / "controls.txt"
    save_controls(out, a, seed=7, scanned=60, surprises=10)
    assert out.read_text().split() == a
    assert json.loads((tmp_path / "controls.txt.json").read_text())["non_surprises"] == 50


def test_scan_markets_takes_given_rows(fake):
    from oddly.backtest.surprises import scan_markets

    gamma, data_api, seen = fake
    rows = [
        _gamma_market("0x" + "1" * 64, "Upset?", ["1", "0"], ["11", "12"]),
        _gamma_market("0x" + "3" * 64, "Open?", ["0.4", "0.6"], ["31", "32"]),  # unresolved: skipped
    ]
    out = list(scan_markets(rows, data_api, max_price=0.2, lookback_hours=48, threshold=0.9))
    assert len(out) == 1 and out[0][1].question == "Upset?"
    assert "/markets/keyset" not in seen
