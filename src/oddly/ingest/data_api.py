"""Client for the Polymarket Data API v2.

Parameters follow https://data-api.polymarket.com/v2/openapi.json (v0.1.0):

- Every response is an envelope `{data, pagination?}`; pagination is cursor-only
  (`pagination.next_cursor` until null, `has_more` exact). Sending `offset` is a 400.
- `/v2/trades` feed cursors carry only the seek anchor and page size, so the same
  filters must be re-sent on every page.
- `/v2/trades?condition=` and `?event_id=` serve a fixed three-year window and
  ignore start/end; `?user=` honours start/end, and `start=1` asks for full history.
- `taker_only` defaults to true (each fill served once, on its taker side).
- `size` is shares; `price` is USDC per share.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from oddly.ingest.http import CachedJsonClient

MAX_IDS_PER_REQUEST = 20  # `condition` / `event_id` accept at most 20 comma-separated values


class Truncated(Exception):
    """A paginated walk hit its page limit before the end of the data."""


class DataApiClient:
    def __init__(self, http: CachedJsonClient, page_size: int = 1000):
        self.http = http
        self.page_size = min(page_size, 1000)

    def _paginate(
        self, path: str, params: dict[str, Any], *, refresh: bool = False, max_pages: int | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield rows page by page. With `max_pages`, stop early and raise
        `Truncated` after the last allowed page if more pages exist."""
        cursor: str | None = None
        pages = 0
        while True:
            if max_pages is not None and pages >= max_pages:
                raise Truncated(f"{path}: more than {max_pages} pages")
            pages += 1
            page_params = dict(params, limit=self.page_size, cursor=cursor)
            body = self.http.get(path, page_params, refresh=refresh)
            yield from body.get("data") or []
            pagination = body.get("pagination") or {}
            cursor = pagination.get("next_cursor")
            if not pagination.get("has_more") or not cursor:
                return

    def iter_trades(
        self,
        *,
        condition: str | list[str] | None = None,
        event_id: str | list[str] | None = None,
        user: str | None = None,
        side: str | None = None,
        taker_only: bool | None = None,
        start: int | None = None,
        end: int | None = None,
        min_cash: float | None = None,
        refresh: bool = False,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Trades for a market (condition), event, or wallet (user).

        For a wallet's full history pass `start=1`. `start`/`end` are only
        honoured by the API on the `user` shape. `min_cash` keeps fills of at
        least that many USDC (`filter_type=CASH`); rows come newest first.
        """
        if sum(x is not None for x in (condition, event_id, user)) != 1:
            raise ValueError("pass exactly one of condition, event_id, user")
        params: dict[str, Any] = {
            "condition": _join_ids(condition),
            "event_id": _join_ids(event_id),
            "user": user,
            "side": side,
            "taker_only": _bool(taker_only),
        }
        if min_cash is not None:
            params.update(filter_type="CASH", filter_amount=f"{min_cash:g}")
        if user is not None:
            params.update(start=start, end=end)
        elif start is not None or end is not None:
            raise ValueError("start/end are only honoured with user=")
        yield from self._paginate("/v2/trades", params, refresh=refresh, max_pages=max_pages)

    def prices_history(
        self, token_id: str, *, bucket_seconds: int = 10800, refresh: bool = False
    ) -> list[dict[str, Any]]:
        """Whole-life price series of one outcome token (`/v2/prices-history`).

        `interval=max` with a 3-hour (10800) or 12-hour (43200) bucket is the
        permanent, unbounded series; older data may be sparser than the bucket.
        A resolved market's series ends with one settlement point (the on-chain
        payout, `resolution_seconds` 0); callers decide whether to keep it.
        """
        return list(self._paginate(
            "/v2/prices-history",
            {"token_id": token_id, "interval": "max", "bucket_seconds": bucket_seconds},
            refresh=refresh,
        ))  # fmt: skip

    def resolutions(self, conditions: list[str], *, refresh: bool = False) -> list[dict[str, Any]]:
        """Resolution state for up to 20 conditions per request (`/v2/resolutions`)."""
        out: list[dict[str, Any]] = []
        for i in range(0, len(conditions), MAX_IDS_PER_REQUEST):
            chunk = conditions[i : i + MAX_IDS_PER_REQUEST]
            body = self.http.get("/v2/resolutions", {"condition": ",".join(chunk)}, refresh=refresh)
            out.extend(body.get("data") or [])
        return out


def _join_ids(v: str | list[str] | None) -> str | None:
    if v is None or isinstance(v, str):
        return v
    if len(v) > MAX_IDS_PER_REQUEST:
        raise ValueError(f"at most {MAX_IDS_PER_REQUEST} ids per request")
    return ",".join(v)


def _bool(v: bool | None) -> str | None:
    return None if v is None else ("true" if v else "false")
