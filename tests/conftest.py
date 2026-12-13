from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from oddly import db
from oddly.ingest.cache import RawCache
from oddly.ingest.data_api import DataApiClient
from oddly.ingest.gamma import GammaClient
from oddly.ingest.http import CachedJsonClient

FIXTURES = Path(__file__).parent / "fixtures"
CONDITION = "0x61f44322c848bbf8738c9ad980a53b52457363662c49e5a73a86c2287a8627a7"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


class FakeApi:
    """httpx transport that serves fixtures and records every request."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.page1 = load_fixture("data_api_trades_page1.json")
        self.page2 = load_fixture("data_api_trades_page2.json")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, q = request.url.path, request.url.params
        if path == "/v2/trades":
            if "offset" in q:
                return httpx.Response(400, json={"error": "offset not allowed", "code": "invalid_request"})
            if q.get("cursor") == self.page1["pagination"]["next_cursor"]:
                return httpx.Response(200, json=self.page2)
            return httpx.Response(200, json=self.page1)
        if path == "/v2/resolutions":
            return httpx.Response(200, json=load_fixture("data_api_resolutions.json"))
        if path == "/markets":
            return httpx.Response(200, json=load_fixture("gamma_markets_by_condition.json"))
        return httpx.Response(404, json={"error": "not found", "code": "not_found"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


@pytest.fixture
def fake_api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def cache(tmp_path) -> RawCache:
    return RawCache(tmp_path / "raw")


@pytest.fixture
def clients(fake_api, cache):
    no_sleep = lambda s: None  # noqa: E731
    data_http = CachedJsonClient("https://data-api.polymarket.com", cache,
                                 transport=fake_api.transport(), sleep=no_sleep)  # fmt: skip
    gamma_http = CachedJsonClient("https://gamma-api.polymarket.com", cache,
                                  transport=fake_api.transport(), sleep=no_sleep)  # fmt: skip
    yield DataApiClient(data_http, page_size=3), GammaClient(gamma_http)
    data_http.close()
    gamma_http.close()


@pytest.fixture
def con():
    c = db.connect(":memory:")
    yield c
    c.close()
