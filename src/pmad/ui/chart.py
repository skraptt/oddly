"""Price chart as inline SVG, drawn on the server (no JavaScript)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html import escape


@dataclass
class Marker:
    time: datetime
    price: float
    label: str
    kind: str = "flagged"  # css class


@dataclass
class VLine:
    time: datetime
    label: str
    kind: str = "decided"


def downsample(series: list[tuple[datetime, float]], max_points: int = 800) -> list[tuple[datetime, float]]:
    """Keep at most max_points: the last price in each equal time bucket, plus
    each bucket's min and max so spikes stay visible."""
    if len(series) <= max_points:
        return series
    t0, t1 = series[0][0], series[-1][0]
    span = (t1 - t0).total_seconds() or 1.0
    n = max_points // 3
    buckets: dict[int, list[tuple[datetime, float]]] = {}
    for t, p in series:
        buckets.setdefault(min(n - 1, int((t - t0).total_seconds() / span * n)), []).append((t, p))
    out: list[tuple[datetime, float]] = []
    for b in sorted(buckets):
        pts = buckets[b]
        keep = {pts[0], min(pts, key=lambda x: x[1]), max(pts, key=lambda x: x[1]), pts[-1]}
        out.extend(sorted(keep))
    return out


def price_chart(
    series: list[tuple[datetime, float]],
    *,
    markers: list[Marker] = (),
    vlines: list[VLine] = (),
    title: str = "",
    width: int = 900,
    height: int = 280,
) -> str:
    if not series and not markers:
        return '<p class="muted">No trades to chart.</p>'
    pad_l, pad_r, pad_t, pad_b = 44, 12, 22, 28
    times = [t for t, _ in series] + [m.time for m in markers] + [v.time for v in vlines]
    t0, t1 = min(times), max(times)
    span = (t1 - t0).total_seconds() or 1.0
    w, h = width - pad_l - pad_r, height - pad_t - pad_b

    def x(t: datetime) -> float:
        return pad_l + (t - t0).total_seconds() / span * w

    def y(p: float) -> float:
        return pad_t + (1 - max(0.0, min(1.0, p))) * h

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}" '
        f'xmlns="http://www.w3.org/2000/svg">',
        f'<text x="{pad_l}" y="14" class="ctitle">{escape(title)}</text>',
    ]
    for p in (0, 0.25, 0.5, 0.75, 1):
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(p):.1f}" y2="{y(p):.1f}" class="grid"/>')
        parts.append(f'<text x="{pad_l - 6}" y="{y(p) + 4:.1f}" class="axis" text-anchor="end">{p:g}</text>')
    for t, anchor in ((t0, "start"), (t1, "end")):
        parts.append(
            f'<text x="{x(t):.1f}" y="{height - 8}" class="axis" text-anchor="{anchor}">'
            f'{t.strftime("%Y-%m-%d %H:%M")}</text>'
        )
    for i, v in enumerate(vlines):
        parts.append(
            f'<line x1="{x(v.time):.1f}" x2="{x(v.time):.1f}" y1="{pad_t}" y2="{pad_t + h}" class="vline {escape(v.kind)}">'
            f"<title>{escape(v.label)}</title></line>"
        )
        right = x(v.time) > pad_l + w * 0.85  # label on the left of lines near the right edge
        lx, anchor = (x(v.time) - 4, "end") if right else (x(v.time) + 4, "start")
        parts.append(
            f'<text x="{lx:.1f}" y="{pad_t + 10 + 13 * i}" class="vlabel" text-anchor="{anchor}">{escape(v.label)}</text>'
        )
    pts = downsample(series)
    if pts:
        d = " ".join(f"{x(t):.1f},{y(p):.1f}" for t, p in pts)
        parts.append(f'<polyline points="{d}" class="price"/>')
    for m in markers:
        parts.append(
            f'<circle cx="{x(m.time):.1f}" cy="{y(m.price):.1f}" r="4" class="marker {escape(m.kind)}">'
            f"<title>{escape(m.label)}</title></circle>"
        )
    parts.append("</svg>")
    return "".join(parts)


def sparkline(
    series: list[tuple[datetime, float]],
    *,
    markers: list[tuple[datetime, float]] = (),
    vline: datetime | None = None,
    label: str = "",
    width: int = 320,
    height: int = 96,
) -> str:
    """A small, axis-free price line on a fixed 0..1 scale (so a move from 5¢
    to 100¢ reads as one), with dots for the flagged trades. Styling comes
    from the page's CSS (.spark-*)."""
    pts = downsample(series, 150)
    times = [t for t, _ in pts] + [t for t, _ in markers] + ([vline] if vline else [])
    if not times:
        return ""
    pad = 6
    t0, t1 = min(times), max(times)
    span = (t1 - t0).total_seconds() or 1.0
    w, h = width - 2 * pad, height - 2 * pad

    def x(t: datetime) -> float:
        return pad + (t - t0).total_seconds() / span * w

    def y(p: float) -> float:
        return pad + (1 - max(0.0, min(1.0, p))) * h

    out = [f'<svg class="spark" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(label)}">']
    out.append(f'<line class="spark-top" x1="{pad}" x2="{width - pad}" y1="{y(1):.1f}" y2="{y(1):.1f}"/>')
    if pts:
        line = " ".join(f"{x(t):.1f},{y(p):.1f}" for t, p in pts)
        out.append(f'<polyline class="spark-line" points="{line}"/>')
    if vline:
        out.append(f'<line class="spark-vline" x1="{x(vline):.1f}" x2="{x(vline):.1f}" y1="{pad}" y2="{height - pad}"/>')
    for t, p in markers:
        out.append(f'<circle class="spark-dot" cx="{x(t):.1f}" cy="{y(p):.1f}" r="4.5"/>')
    out.append("</svg>")
    return "".join(out)
