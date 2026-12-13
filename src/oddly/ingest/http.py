"""Polite, cached JSON GET client shared by the Data and Gamma API clients."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from oddly.ingest.cache import RawCache, strip_profile_fields

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"{status} from {url}: {body[:300]}")
        self.status = status


class CachedJsonClient:
    """GET JSON with a raw-response cache, request spacing and Retry-After handling."""

    def __init__(
        self,
        base_url: str,
        cache: RawCache,
        *,
        min_interval_seconds: float = 0.25,
        max_retries: int = 5,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.base_url = base_url.rstrip("/")
        self.cache = cache
        self.min_interval = min_interval_seconds
        self.max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self._http = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": "oddly/0.1 (open-source anomaly detector)"},
        )
        self.requests_sent = 0

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _wait_turn(self) -> None:
        if self._last_request is not None:
            wait = self.min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def get(self, path: str, params: dict[str, Any] | None = None, *, refresh: bool = False) -> Any:
        url = f"{self.base_url}{path}"
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if not refresh:
            cached = self.cache.get(url, params)
            if cached is not None:
                return cached

        for attempt in range(self.max_retries + 1):
            self._wait_turn()
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as e:  # dropped connection, timeout, ...
                self.requests_sent += 1
                if attempt >= self.max_retries:
                    raise
                delay = min(2**attempt, 60)
                log.warning("%s on %s, retrying in %.1fs", type(e).__name__, url, delay)
                self._sleep(delay)
                continue
            self.requests_sent += 1
            if resp.status_code == 200:
                body = strip_profile_fields(resp.json())
                self.cache.put(url, params, body)
                return body
            if resp.status_code in RETRYABLE_STATUS and attempt < self.max_retries:
                delay = _retry_after(resp) or min(2**attempt, 60)
                log.warning("%s on %s, retrying in %.1fs", resp.status_code, url, delay)
                self._sleep(delay)
                continue
            raise ApiError(resp.status_code, resp.text, str(resp.url))
        raise AssertionError("unreachable")


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None
