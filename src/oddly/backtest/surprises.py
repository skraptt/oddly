"""Find resolved markets with a surprise outcome, to build backtest sets.

A market is a surprise when its winning outcome was still priced as unlikely
(below `max_price`) at some point in the `lookback_hours` before the outcome
became known. Only such markets can produce rule 2 alerts, and they are where
rule 1 matters most; a sample of markets won by the favourite says nothing
about either rule.

This is a screen, not a detector: it only picks markets to load. It reads the
winning outcome's whole-life price series (one request per market, 3-hour or
coarser points) and uses the same deciding-time definition as rule 2 (start of
the final unbroken run at or above the threshold). Rule 2 then works from the
actual trades, so the screen can be approximate without affecting any alert.
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from oddly.ingest.data_api import DataApiClient
from oddly.ingest.gamma import GammaClient
from oddly.ingest.normalize import market_from_gamma, to_utc_naive


@dataclass(frozen=True)
class PricePoint:
    ts: datetime
    price: float


@dataclass(frozen=True)
class Surprise:
    condition_id: str
    question: str | None
    winning_outcome: str | None
    deciding_time: datetime
    deciding_time_source: str
    min_price_before: float
    price_at_window_start: float | None
    volume_shares: float | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def price_points(raw: list[dict[str, Any]]) -> list[PricePoint]:
    """Price series without the settlement point a resolved market's series ends with."""
    pts = sorted(raw, key=lambda p: p["timestamp"])
    if pts and pts[-1].get("resolution_seconds") == 0 and pts[-1]["price"] in (0, 1):
        pts = pts[:-1]
    return [PricePoint(to_utc_naive(int(p["timestamp"])), float(p["price"])) for p in pts]


def price_deciding_time(points: list[PricePoint], threshold: float) -> datetime | None:
    """Start of the final unbroken run of points at or above `threshold`.

    None if the series never ends above the threshold.
    """
    if not points or points[-1].price < threshold:
        return None
    start = None
    for p in reversed(points):
        if p.price < threshold:
            break
        start = p.ts
    return start


def assess(
    points: list[PricePoint],
    *,
    threshold: float,
    max_price: float,
    lookback_hours: float,
    fallback_time: datetime | None,
) -> tuple[datetime, str, float, float | None] | None:
    """(deciding_time, source, min price in the lookback, price at its start),
    or None when there is no deciding time or no price before it."""
    deciding = price_deciding_time(points, threshold)
    source = f"price >= {threshold:g} (3h+ series)"
    if deciding is None:
        if fallback_time is None:
            return None
        deciding, source = fallback_time, "resolved_at"
    window_start = deciding - timedelta(hours=lookback_hours)
    before = [p for p in points if window_start <= p.ts < deciding]
    if not before:
        # Sparse series: use the last point before the window as its price.
        earlier = [p for p in points if p.ts < window_start]
        if not earlier:
            return None
        before = [earlier[-1]]
    at_start = max((p for p in points if p.ts <= window_start), key=lambda p: p.ts, default=None)
    return deciding, source, min(p.price for p in before), at_start.price if at_start else None


def find_surprises(
    gamma: GammaClient,
    data_api: DataApiClient,
    *,
    end_date_min: str,
    end_date_max: str,
    max_price: float,
    lookback_hours: float,
    threshold: float,
    min_volume_shares: float | None = None,
    max_scan: int = 200,
) -> Iterator[tuple[dict[str, Any], Surprise | None]]:
    """Yield (gamma market row, Surprise or None) for each resolved binary
    market scanned, at most `max_scan` price-series requests."""
    rows = (
        row for row in gamma.iter_markets(closed=True, end_date_min=end_date_min, end_date_max=end_date_max)
        if min_volume_shares is None or (row.get("volumeNum") or 0) >= min_volume_shares
    )  # fmt: skip
    yield from scan_markets(
        rows, data_api, max_price=max_price, lookback_hours=lookback_hours, threshold=threshold, max_scan=max_scan
    )


def scan_markets(
    rows: Iterable[dict[str, Any]],
    data_api: DataApiClient,
    *,
    max_price: float,
    lookback_hours: float,
    threshold: float,
    max_scan: int | None = None,
) -> Iterator[tuple[dict[str, Any], Surprise | None]]:
    """Screen the given Gamma market rows; non-binary or unresolved rows are skipped."""
    scanned = 0
    for row in rows:
        if max_scan is not None and scanned >= max_scan:
            return
        market = market_from_gamma(row)
        if market.winning_outcome_index is None or len(market.token_ids) != 2:
            continue
        scanned += 1
        raw = data_api.prices_history(market.token_ids[market.winning_outcome_index])
        result = assess(
            price_points(raw), threshold=threshold, max_price=max_price,
            lookback_hours=lookback_hours, fallback_time=market.resolved_at,
        )  # fmt: skip
        if result is None or result[2] >= max_price:
            yield row, None
            continue
        deciding, source, min_before, at_start = result
        yield row, Surprise(
            condition_id=market.condition_id,
            question=market.question,
            winning_outcome=market.winning_outcome,
            deciding_time=deciding,
            deciding_time_source=source,
            min_price_before=round(min_before, 4),
            price_at_window_start=None if at_start is None else round(at_start, 4),
            volume_shares=row.get("volumeNum"),
        )


def save_surprises(path, surprises: list[Surprise]) -> None:
    """One condition id per line (for `ingest-market --from-file`), plus a JSON sidecar."""
    from pathlib import Path

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{s.condition_id}\n" for s in surprises))
    path.with_suffix(path.suffix + ".json").write_text(
        json.dumps([s.as_dict() for s in surprises], indent=1, default=str)
    )


def sample_controls(condition_ids: list[str], n: int, seed: int) -> list[str]:
    """A seeded random sample of scanned markets that were not surprises.

    Loaded next to the surprise set, it gives the rule baselines an unselected
    stratum: the surprise set alone makes every late long shot look informed.
    Sorting first makes the sample depend only on the ids and the seed.
    """
    ids = sorted(set(condition_ids))
    return sorted(random.Random(seed).sample(ids, min(n, len(ids))))


def save_controls(path, condition_ids: list[str], *, seed: int, scanned: int, surprises: int) -> None:
    """Control ids, one per line, plus a JSON sidecar with how they were drawn."""
    from pathlib import Path

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{c}\n" for c in condition_ids))
    meta = {"seed": seed, "scanned": scanned, "surprises": surprises,
            "non_surprises": scanned - surprises, "sampled": len(condition_ids)}  # fmt: skip
    path.with_suffix(path.suffix + ".json").write_text(json.dumps(meta, indent=1))
