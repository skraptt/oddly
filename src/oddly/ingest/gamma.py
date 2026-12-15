"""Client for the Polymarket Gamma API (market metadata).

Parameters follow https://gamma-api.polymarket.com/openapi.json:

- `/markets` defaults to open, active markets. A lookup by `condition_ids`
  needs `closed=any` and `active=any` to also return closed/inactive markets
  (both are only allowed together with an identifier filter).
- `/markets/keyset` pages with `after_cursor` / `next_cursor` and returns
  `{"markets": [...], "next_cursor": ...}`.
- Array params (`condition_ids`, ...) are passed by repeating the key.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from oddly.ingest.http import CachedJsonClient


class GammaClient:
    def __init__(self, http: CachedJsonClient, page_size: int = 500, ids_per_request: int = 50):
        self.http = http
        self.page_size = page_size
        self.ids_per_request = ids_per_request

    def markets_by_condition(
        self, condition_ids: list[str], *, refresh: bool = False
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        ids = sorted(set(condition_ids))
        for i in range(0, len(ids), self.ids_per_request):
            chunk = ids[i : i + self.ids_per_request]
            params = {"condition_ids": chunk, "closed": "any", "active": "any", "limit": len(chunk)}
            out.extend(self.http.get("/markets", params, refresh=refresh) or [])
        return out

    def iter_markets(
        self,
        *,
        closed: bool | None = None,
        end_date_min: str | None = None,
        end_date_max: str | None = None,
        volume_num_min: float | None = None,
        refresh: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """Walk `/markets/keyset` with the given filters (None leaves a filter out of the URL)."""
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {
                "limit": self.page_size,
                "closed": None if closed is None else str(closed).lower(),
                "end_date_min": end_date_min,
                "end_date_max": end_date_max,
                "volume_num_min": None if volume_num_min is None else f"{volume_num_min:g}",
                "after_cursor": cursor,
            }
            body = self.http.get("/markets/keyset", params, refresh=refresh)
            markets = body.get("markets") or []
            yield from markets
            cursor = body.get("next_cursor")
            if not markets or not cursor:
                return
