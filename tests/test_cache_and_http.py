import gzip
import json

import httpx
import pytest

from oddly.ingest.cache import RawCache, request_key, strip_profile_fields
from oddly.ingest.http import ApiError, CachedJsonClient


def test_request_key_ignores_param_order_and_none():
    a = request_key("https://x/v2/trades", {"condition": "0x1", "limit": 3, "cursor": None})
    b = request_key("https://x/v2/trades", {"limit": 3, "condition": "0x1"})
    assert a == b
    assert a != request_key("https://x/v2/trades", {"limit": 4, "condition": "0x1"})


def test_cache_roundtrip_stores_request_and_time(tmp_path):
    cache = RawCache(tmp_path)
    path = cache.put("https://data-api.polymarket.com/v2/trades", {"limit": 3}, {"data": [1]})
    assert cache.get("https://data-api.polymarket.com/v2/trades", {"limit": 3}) == {"data": [1]}
    assert path.parent.name == "v2_trades"
    with gzip.open(path, "rt") as f:
        record = json.load(f)
    assert record["params"] == {"limit": 3} and "fetched_at" in record


def test_profile_fields_are_stripped_recursively():
    body = {"data": [{"proxy_wallet": "0xa", "name": "x", "bio": "y", "pseudonym": "z"}]}
    assert strip_profile_fields(body) == {"data": [{"proxy_wallet": "0xa"}]}


def _client(handler, cache, sleeps):
    return CachedJsonClient(
        "https://api.test", cache, transport=httpx.MockTransport(handler),
        sleep=sleeps.append, min_interval_seconds=0,
    )  # fmt: skip


def test_cached_request_is_never_sent_twice(cache):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"data": [], "name": "dropped"})

    c = _client(handler, cache, [])
    assert c.get("/v2/x", {"a": 1}) == {"data": []}
    assert c.get("/v2/x", {"a": 1}) == {"data": []}
    assert len(calls) == 1
    c.get("/v2/x", {"a": 1}, refresh=True)
    assert len(calls) == 2


def test_retry_after_is_honoured_on_429(cache):
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "7"}, json={"code": "rate_limited"}),
        httpx.Response(503, json={"code": "request_timeout"}),
        httpx.Response(200, json={"ok": True}),
    ])  # fmt: skip
    sleeps = []
    c = _client(lambda req: next(responses), cache, sleeps)
    assert c.get("/v2/x") == {"ok": True}
    assert sleeps == [7.0, 2.0]  # Retry-After, then exponential backoff (2**1)
    assert c.requests_sent == 3


def test_client_errors_raise_and_are_not_cached(cache):
    c = _client(lambda req: httpx.Response(400, json={"error": "bad"}), cache, [])
    with pytest.raises(ApiError) as exc:
        c.get("/v2/x", {"a": 1})
    assert exc.value.status == 400
    assert cache.get("https://api.test/v2/x", {"a": 1}) is None


def test_requests_are_spaced(cache):
    now = [100.0]
    sleeps = []
    c = CachedJsonClient(
        "https://api.test", cache, min_interval_seconds=0.25,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
        sleep=sleeps.append, clock=lambda: now[0],
    )  # fmt: skip
    c.get("/a")
    now[0] += 0.1
    c.get("/b")
    assert sleeps == [pytest.approx(0.15)]


def test_dropped_connections_are_retried_then_raised(cache):
    calls = iter([httpx.RemoteProtocolError("Server disconnected"), httpx.Response(200, json={"ok": True})])

    def handler(req):
        r = next(calls)
        if isinstance(r, Exception):
            raise r
        return r

    sleeps = []
    c = _client(handler, cache, sleeps)
    assert c.get("/v2/x") == {"ok": True}
    assert sleeps == [1] and c.requests_sent == 2

    def always_down(req):
        raise httpx.ConnectError("down")

    c = _client(always_down, cache, [])
    with pytest.raises(httpx.ConnectError):
        c.get("/v2/y")
