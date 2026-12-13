"""Sampling frame for backtests: which resolved markets a backtest speaks for.

The frame is every closed, resolved, binary market whose end date falls in a
range, with at least `min_volume_shares` of volume, minus the market types the
rules are not about (config/frame.yaml): sports games and recurring price
markets (crypto "up or down", strike ladders), where nobody decides the
outcome and the "deciding time" is just the clock. A seeded random sample of
the frame is then screened by `find-surprises --from-file`, which splits it
into a surprise stratum and the rest; their shares of the sample are their
shares of the frame.

Gamma's keyset listing does not apply the end-date filters reliably, so the
range is also checked here, on each market's `endDate`. The listing runs in id
order, which follows creation time, and a market created after the range
cannot end inside it: once `stop_after_created_past` rows in a row were all
created after `end_to`, the listing is stopped instead of read to the end.
"""

from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict

from oddly.config import PROJECT_ROOT
from oddly.ingest.normalize import market_from_gamma

DEFAULT_FRAME = PROJECT_ROOT / "config" / "frame.yaml"


class FrameConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_volume_shares: float = 20000
    exclude_sports: bool = True
    exclude_series_patterns: list[str] = []
    exclude_question_patterns: list[str] = []


def load_frame_config(path: Path | str = DEFAULT_FRAME) -> tuple[FrameConfig, str]:
    text = Path(path).read_text()
    return FrameConfig.model_validate(yaml.safe_load(text) or {}), text


def _event(row: dict[str, Any]) -> dict[str, Any]:
    events = row.get("events") or []
    return events[0] if events else {}


def exclusion_reason(row: dict[str, Any], cfg: FrameConfig) -> str | None:
    """Why a market is outside the frame by type, or None."""
    ev = _event(row)
    if cfg.exclude_sports and (row.get("sportsMarketType") or row.get("gameStartTime") or ev.get("gameId")):
        return "sports"
    series = ev.get("seriesSlug") or ""
    for pat in cfg.exclude_series_patterns:
        if series and re.search(pat, series, re.I):
            return "series"
    text = f"{row.get('question') or ''} {row.get('slug') or ''}"
    for pat in cfg.exclude_question_patterns:
        if re.search(pat, text, re.I):
            return "question"
    return None


@dataclass
class Frame:
    condition_ids: list[str] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)


def classify(row: dict[str, Any], *, end_from: str, end_to: str, cfg: FrameConfig) -> tuple[str, str | None]:
    """(outcome, condition id): outcome is "in frame" or why the market is not in it."""
    end = (row.get("endDate") or "")[:10]
    if not end or not end_from <= end <= end_to:
        return "end date outside range", None
    if (row.get("volumeNum") or 0) < cfg.min_volume_shares:
        return "volume below minimum", None
    market = market_from_gamma(row)
    if market.winning_outcome_index is None or len(market.token_ids) != 2:
        return "not a resolved binary market", None
    reason = exclusion_reason(row, cfg)
    if reason:
        return f"excluded: {reason}", None
    return "in frame", market.condition_id


def build_frame(
    rows: Iterable[dict[str, Any]],
    *,
    end_from: str,
    end_to: str,
    cfg: FrameConfig,
    stop_after_created_past: int | None = 1000,
) -> Frame:
    """Filter Gamma market rows into the frame. `end_to` is inclusive (YYYY-MM-DD).

    Rows are counted once per Gamma market id, so overlapping listings (e.g.
    several cached passes) give the same frame as one clean pass.
    """
    frame = Frame()
    seen_rows: set[Any] = set()
    seen: set[str] = set()
    created_past = 0
    for row in rows:
        created = (row.get("createdAt") or "")[:10]
        created_past = created_past + 1 if created > end_to else 0
        if stop_after_created_past and created_past >= stop_after_created_past:
            frame.counts["stopped: listing past the range"] = 1
            break
        rid = row.get("id") or row.get("conditionId")
        if rid in seen_rows:
            continue
        seen_rows.add(rid)
        frame.counts["listed"] += 1
        outcome, cid = classify(row, end_from=end_from, end_to=end_to, cfg=cfg)
        if cid is None:
            frame.counts[outcome] += 1
            continue
        if cid in seen:
            frame.counts["duplicate condition id"] += 1
            continue
        seen.add(cid)
        frame.condition_ids.append(cid)
    frame.counts["in frame"] = len(frame.condition_ids)
    return frame


def cached_listing(cache_dir: Path | str, base_url: str, workers: int = 32) -> Iterator[dict[str, Any]]:
    """Every market row in the cached `/markets/keyset` pages, in file-name order.

    Gamma's cursors change between runs, so a fresh listing never hits the
    cache; the stored pages are the record of what was listed. Rows can repeat
    across passes; `build_frame` counts each market id once. Files are read by
    a thread pool, since reading thousands of small files is latency bound.
    """
    host = urlsplit(base_url).netloc
    paths = sorted((Path(cache_dir) / host / "markets_keyset").glob("*.json.gz"))

    def read(path: Path) -> list[dict[str, Any]]:
        with gzip.open(path, "rt") as f:
            return (json.load(f)["body"] or {}).get("markets") or []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i in range(0, len(paths), 4 * workers):
            for rows in pool.map(read, paths[i : i + 4 * workers]):
                yield from rows


def save_sample(path: Path | str, sample: list[str], meta: dict[str, Any]) -> None:
    """Sample ids, one per line (for `find-surprises --from-file`), plus a JSON sidecar."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{c}\n" for c in sample))
    path.with_suffix(path.suffix + ".json").write_text(json.dumps(meta, indent=1))
