import json
from datetime import datetime, timedelta

import pytest

import oddly.watch as watch
from oddly import db
from oddly.backtest.frame import FrameConfig
from oddly.ingest.data_api import Truncated
from oddly.ingest.normalize import market_from_gamma

NOW = datetime(2026, 12, 26, 12)
FRAME = FrameConfig(min_volume_shares=1000, exclude_question_patterns=[r"\bup or down\b"])
CFG = watch.WatchConfig(version="test", ends_within_days=7, window_hours=48, max_entry_price=0.20,
                        min_position_usdc=500, min_trade_usdc=50, max_pages_per_batch=5)  # fmt: skip
LOADED = watch.LoadedWatch(CFG, "version: test\n", "testhash")


def cid(n):
    return "0x" + f"{n:x}".rjust(64, "0")


def row(n, *, end=NOW + timedelta(days=2), vol=5000, closed=False, prices=("0.1", "0.9"), question="Will it happen?"):
    return {
        "conditionId": cid(n), "question": question, "slug": f"m-{n}", "outcomes": '["Yes", "No"]',
        "outcomePrices": json.dumps(list(prices)), "clobTokenIds": json.dumps([f"{n}1", f"{n}2"]),
        "closed": closed, "volumeNum": vol, "endDate": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }  # fmt: skip


def fill(n, wallet, *, hours_ago, usdc, price, token="1", tx=None):
    ts = int((NOW - timedelta(hours=hours_ago) - datetime(1970, 1, 1)).total_seconds())
    return {
        "condition_id": cid(n), "proxy_wallet": wallet, "token_id": f"{n}{token}", "outcome": "Yes",
        "side": "BUY", "price": price, "size": usdc / price, "timestamp": ts,
        "transaction_hash": tx or f"0x{wallet}{n}{hours_ago}",
    }  # fmt: skip


class FakeGamma:
    def __init__(self, rows):
        self.rows = rows

    def iter_markets(self, **kw):
        assert kw["closed"] is False and kw["refresh"] is True
        yield from self.rows


class FakeDataApi:
    """Global buy feed, newest first, like /v2/trades with condition=..."""

    def __init__(self, fills, truncate=False):
        self.fills = sorted(fills, key=lambda f: -f["timestamp"])
        self.truncate, self.calls = truncate, []

    def iter_trades(self, *, condition, side, min_cash, refresh, max_pages):
        self.calls.append({"condition": list(condition), "side": side, "min_cash": min_cash})
        yield from (f for f in self.fills if f["condition_id"] in condition)
        if self.truncate:
            raise Truncated("more pages")


@pytest.fixture
def resolved(monkeypatch):
    """ingest_markets stand-in: market n resolves to outcome winners[n] (None = still open)."""
    winners: dict[int, int | None] = {}

    def ingest(con, gamma, data_api, ids, refresh=False):
        for c in ids:
            n = int(c, 16)
            w = winners.get(n)
            prices = ("0.1", "0.9") if w is None else (("1", "0") if w == 0 else ("0", "1"))
            db.upsert_markets(con, [market_from_gamma(row(n, closed=w is not None, prices=prices))])
        return len(ids)

    monkeypatch.setattr(watch, "ingest_markets", ingest)
    return winners


def test_scope_keeps_open_binary_frame_markets_ending_soon():
    assert watch.in_scope(row(1), now=NOW, cfg=CFG, frame=FRAME) is None
    assert watch.in_scope(row(2, end=NOW + timedelta(days=9)), now=NOW, cfg=CFG, frame=FRAME) == "end date outside range"
    assert watch.in_scope(row(3, end=NOW - timedelta(hours=1)), now=NOW, cfg=CFG, frame=FRAME) == "end date outside range"
    assert watch.in_scope(row(4, vol=10), now=NOW, cfg=CFG, frame=FRAME) == "volume below minimum"
    assert watch.in_scope(row(5, question="BTC up or down?"), now=NOW, cfg=CFG, frame=FRAME) == "excluded: question"
    assert watch.in_scope(row(6, closed=True), now=NOW, cfg=CFG, frame=FRAME) == "closed"


def test_aggregate_qualifies_large_cheap_positions_only():
    fills = [
        fill(1, "a", hours_ago=3, usdc=300, price=0.10),
        fill(1, "a", hours_ago=2, usdc=300, price=0.15),    # a: 600 USDC below 0.20 -> qualifies
        fill(1, "b", hours_ago=2, usdc=400, price=0.10),    # b: too small
        fill(1, "c", hours_ago=2, usdc=900, price=0.40),    # c: not a long shot
        fill(1, "d", hours_ago=2, usdc=300, price=0.05),
        fill(1, "d", hours_ago=1, usdc=300, price=0.05, token="2"),  # d: two outcomes, 300 each
    ]  # fmt: skip
    out = watch.aggregate(fills, CFG)
    assert [p["wallet"] for p in out] == ["a"]
    a = out[0]
    assert a["usdc"] == pytest.approx(600) and a["n_trades"] == 2
    assert a["avg_price"] == pytest.approx(600 / (3000 + 2000))
    assert a["last_buy"] - a["first_buy"] == timedelta(hours=1)


def test_watch_freezes_entries_and_scores_them_after_resolution(con, resolved):
    gamma = FakeGamma([row(1), row(2), row(3, vol=10)])
    fills = [
        fill(1, "a", hours_ago=5, usdc=1000, price=0.10),   # inside the window
        fill(2, "b", hours_ago=10, usdc=800, price=0.20 - 1e-9),
        fill(2, "e", hours_ago=60, usdc=5000, price=0.05),  # older than the window: never read
    ]  # fmt: skip
    api = FakeDataApi(fills)
    r = watch.run_watch(con, gamma, api, LOADED, FRAME, now=NOW)
    assert (r.in_scope, r.qualifying, r.new_entries, r.batches) == (2, 2, 2, 1)
    assert api.calls == [{"condition": [cid(1), cid(2)], "side": "BUY", "min_cash": 50}]
    entries = watch.watch_entries(con)
    assert {e["wallet"] for e in entries} == {"a", "b"} and all(e["won"] is None for e in entries)
    assert entries[0]["config_hash"] == "testhash" and entries[0]["tx_hashes"]

    # Next day: the same position is seen again (bigger now) but the entry stays as first recorded.
    later = NOW + timedelta(days=1)
    api2 = FakeDataApi([fill(1, "a", hours_ago=-20, usdc=4000, price=0.10)])
    resolved[1] = 0  # market 1 resolves to "Yes": wallet a's outcome won
    r2 = watch.run_watch(con, gamma, api2, LOADED, FRAME, now=later)
    assert r2.new_entries == 0
    a = next(e for e in watch.watch_entries(con) if e["wallet"] == "a")
    assert a["usdc"] == pytest.approx(1000) and a["first_seen"] == NOW and a["won"] is True

    t = watch.track_record(watch.watch_entries(con), reps=200)
    assert (t["entries"], t["open"], t["resolved"], t["wins"]) == (2, 1, 1, 1)
    assert t["lift"] == pytest.approx(1 / 0.10)
    runs = con.execute("SELECT count(*) FROM watch_runs").fetchone()[0]
    assert runs == 2


def test_truncated_batch_is_counted(con, resolved):
    api = FakeDataApi([fill(1, "a", hours_ago=1, usdc=1000, price=0.10)], truncate=True)
    r = watch.run_watch(con, FakeGamma([row(1)]), api, LOADED, FRAME, now=NOW)
    assert r.truncated_batches == 1 and r.new_entries == 1


def test_track_record_with_nothing_resolved():
    t = watch.track_record([])
    assert t["lift"] is None and t["entries"] == 0


def test_shipped_watch_config_loads():
    w = watch.load_watch_config()
    assert w.config.max_entry_price == 0.20 and len(w.config_hash) == 16


def test_public_page_is_market_level_without_wallets(con, resolved, tmp_path):
    wallet = "0x" + "ab" * 20
    api = FakeDataApi([fill(1, wallet, hours_ago=2, usdc=1500, price=0.10), fill(2, wallet, hours_ago=2, usdc=900, price=0.05)])
    watch.run_watch(con, FakeGamma([row(1), row(2)]), api, LOADED, FRAME, now=NOW)
    resolved[2] = 1  # market 2 resolves "No": the position lost
    watch.run_watch(con, FakeGamma([]), FakeDataApi([]), LOADED, FRAME, now=NOW + timedelta(days=1))
    page = watch.export_watch_page(con, tmp_path, LOADED, now=NOW).read_text()
    data = json.loads((tmp_path / "watch.json").read_text())
    assert wallet not in page and wallet not in json.dumps(data) and "w-" not in page.split("</style>")[1]
    assert [m["condition_id"] for m in data["open_markets"]] == [cid(1)]
    assert data["resolved_markets"][0]["wins"] == 0 and data["track_record"]["resolved"] == 1
    assert "Too early to read" in page and "insider" not in page.lower()
