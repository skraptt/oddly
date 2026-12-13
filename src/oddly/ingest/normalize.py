"""Raw API rows -> normalized Market / Trade models."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from oddly.models import Market, Side, Trade, TradeSource


def to_utc_naive(value: Any) -> datetime | None:
    """Epoch seconds or ISO-8601 string -> naive UTC datetime."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC).replace(tzinfo=None)
    s = str(value).strip().replace(" ", "T", 1)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if s.endswith("+00"):  # Gamma closedTime looks like "2020-11-02 16:31:01+00"
        s += ":00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _json_list(value: Any) -> list[str]:
    """Gamma encodes arrays as JSON strings, e.g. '["Yes", "No"]'."""
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return [str(x) for x in value]
    return [str(x) for x in json.loads(value)]


def data_api_fill_key(row: dict[str, Any]) -> tuple:
    """Fields that identify a Data API trade row (the API exposes no log index)."""
    return (
        row["transaction_hash"].lower(), row["proxy_wallet"].lower(), str(row["token_id"]),
        row["side"].upper(), row["size"], row["price"], row["timestamp"],
    )  # fmt: skip


def trade_from_data_api(
    row: dict[str, Any], *, taker_only: bool = True, occurrence: int = 0
) -> Trade:
    """`occurrence` numbers rows with an identical fill key within one feed walk,
    so two identical fills in one transaction keep distinct ids. Every feed that
    contains a fill also contains its identical twins, so ids agree across feeds.
    """
    outcome_index = row.get("outcome_index")
    if outcome_index == 999:  # API sentinel: outcome could not be labelled
        outcome_index = None
    tx = row["transaction_hash"]
    wallet = row["proxy_wallet"]
    return Trade(
        trade_id=Trade.make_id("api", *data_api_fill_key(row), occurrence),
        source=TradeSource.DATA_API,
        tx_hash=tx,
        condition_id=row.get("condition_id"),
        token_id=str(row["token_id"]),
        wallet=wallet,
        side=Side(row["side"].upper()),
        outcome=row.get("outcome") or None,
        outcome_index=outcome_index,
        price=float(row["price"]),
        size=float(row["size"]),
        timestamp=to_utc_naive(int(row["timestamp"])),
        role="taker" if taker_only else None,
    )


def market_from_gamma(row: dict[str, Any], resolved_at: datetime | None = None) -> Market:
    """Build a Market from a Gamma `/markets` row.

    The winner is read from `outcomePrices` only when the market is closed and
    exactly one outcome settled at 1. Anything else (open, ties, 50/50 splits)
    leaves `winning_outcome` empty. `resolved_at` should come from the Data API
    `/v2/resolutions` when available; Gamma's `closedTime` is the fallback.
    """
    outcomes = _json_list(row.get("outcomes"))
    prices = [float(p) for p in _json_list(row.get("outcomePrices"))]
    closed = bool(row.get("closed"))
    win_idx: int | None = None
    if closed and prices and len(prices) == len(outcomes):
        winners = [i for i, p in enumerate(prices) if p >= 0.999]
        losers = [i for i, p in enumerate(prices) if p <= 0.001]
        if len(winners) == 1 and len(winners) + len(losers) == len(prices):
            win_idx = winners[0]

    events = row.get("events") or []
    event = events[0] if events else {}
    return Market(
        condition_id=row["conditionId"],
        gamma_id=str(row["id"]) if row.get("id") is not None else None,
        question=row.get("question"),
        slug=row.get("slug"),
        category=row.get("category") or event.get("category"),
        event_slug=event.get("slug"),
        outcomes=outcomes,
        token_ids=_json_list(row.get("clobTokenIds")),
        created_at=to_utc_naive(row.get("createdAt")),
        end_date=to_utc_naive(row.get("endDate")),
        closed=closed,
        resolved_at=resolved_at or (to_utc_naive(row.get("closedTime")) if closed else None),
        winning_outcome=outcomes[win_idx] if win_idx is not None else None,
        winning_outcome_index=win_idx,
    )


def resolved_at_from_resolution(row: dict[str, Any]) -> datetime | None:
    """Resolution time from a Data API `/v2/resolutions` row, if it has resolved.

    Condition-keyed rows carry `resolved_at` (RFC3339). Question-keyed rows only
    carry `last_update_timestamp` (epoch seconds as a string), which for a
    resolved row is the resolving lifecycle event. Condition-keyed rows give it
    as RFC3339 instead.
    """
    if row.get("status") != "resolved":
        return None
    if row.get("resolved_at"):
        return to_utc_naive(row["resolved_at"])
    ts = row.get("last_update_timestamp")
    if not ts:
        return None
    return to_utc_naive(int(ts)) if str(ts).isdigit() else to_utc_naive(ts)
