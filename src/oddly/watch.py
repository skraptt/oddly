"""Open-market watch list: large cheap buys in markets that have not resolved yet.

The backtest and the live queue look at markets after they resolve. The watch
list looks before: each run lists open markets ending within a few days,
keeps the backtest frame's market types, and records every wallet whose buys
of one outcome below `max_entry_price` in the last `window_hours` add up to at
least `min_position_usdc` (config/watch.yaml).

An entry is written once, the first time it qualifies, and never changed. Its
outcome is joined from the market only after the market resolves, so the
watch list keeps a forward track record: how often such positions won,
against how often their entry prices said they would. The backtest found that
late long shots are priced about right on average (docs/methodology.md); the
track record tests that out of sample. An entry means "requires review",
never that anyone knew anything.

Reproducible: every raw response is cached, each entry stores the config hash
and the transactions it was built from, and each run stores its config.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import yaml
from pydantic import BaseModel, ConfigDict, Field

from oddly import db
from oddly.backtest.frame import FrameConfig, exclusion_reason
from oddly.backtest.stats import MarketBootstrap, by_market, lift_interval
from oddly.config import config_file
from oddly.ingest.data_api import MAX_IDS_PER_REQUEST, DataApiClient, Truncated
from oddly.ingest.gamma import GammaClient
from oddly.ingest.normalize import market_from_gamma, to_utc_naive
from oddly.ingest.pipeline import ingest_markets

DEFAULT_WATCH = config_file("watch.yaml")


class WatchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    ends_within_days: float = Field(default=7, gt=0)
    window_hours: float = Field(default=48, gt=0)
    max_entry_price: float = Field(default=0.20, gt=0, lt=1)
    min_position_usdc: float = Field(default=500, ge=0)
    min_trade_usdc: float = Field(default=50, ge=0)
    max_pages_per_batch: int = Field(default=20, ge=1)


@dataclass
class LoadedWatch:
    config: WatchConfig
    yaml_text: str
    config_hash: str


def load_watch_config(path: Path | str = DEFAULT_WATCH) -> LoadedWatch:
    text = Path(path).read_text()
    cfg = WatchConfig.model_validate(yaml.safe_load(text) or {})
    return LoadedWatch(cfg, text, hashlib.sha256(text.encode()).hexdigest()[:16])


@dataclass
class WatchResult:
    listed: int = 0
    in_scope: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    batches: int = 0
    truncated_batches: int = 0
    fills: int = 0
    qualifying: int = 0
    new_entries: int = 0
    refreshed_markets: int = 0

    def stats(self) -> dict[str, Any]:
        return dict(self.__dict__)


def in_scope(row: dict[str, Any], *, now: datetime, cfg: WatchConfig, frame: FrameConfig) -> str | None:
    """Why an open market is outside the watch list's scope, or None."""
    end = to_utc_naive(row.get("endDate"))
    if end is None or not now < end <= now + timedelta(days=cfg.ends_within_days):
        return "end date outside range"
    if row.get("closed"):
        return "closed"
    if (row.get("volumeNum") or 0) < frame.min_volume_shares:
        return "volume below minimum"
    if len(market_from_gamma(row).token_ids) != 2:
        return "not binary"
    reason = exclusion_reason(row, frame)
    return f"excluded: {reason}" if reason else None


def entry_id(wallet: str, condition_id: str, token_id: str) -> str:
    return hashlib.sha256(f"{wallet}|{condition_id}|{token_id}".lower().encode()).hexdigest()[:16]


def aggregate(fills: list[dict[str, Any]], cfg: WatchConfig) -> list[dict[str, Any]]:
    """Data API buy rows (already inside the window) -> qualifying positions."""
    pos: dict[tuple[str, str, str], dict[str, Any]] = {}
    for f in fills:
        price = float(f["price"])
        if f.get("side", "BUY").upper() != "BUY" or price >= cfg.max_entry_price:
            continue
        key = (f["proxy_wallet"].lower(), f["condition_id"].lower(), str(f["token_id"]))
        ts = to_utc_naive(int(f["timestamp"]))
        p = pos.setdefault(key, {
            "wallet": key[0], "condition_id": key[1], "token_id": key[2], "outcome": f.get("outcome"),
            "usdc": 0.0, "shares": 0.0, "n_trades": 0, "tx_hashes": set(), "first_buy": ts, "last_buy": ts,
        })  # fmt: skip
        size = float(f["size"])
        p["usdc"] += size * price
        p["shares"] += size
        p["n_trades"] += 1
        p["tx_hashes"].add(f["transaction_hash"].lower())
        p["first_buy"], p["last_buy"] = min(p["first_buy"], ts), max(p["last_buy"], ts)
    out = []
    for p in pos.values():
        if p["usdc"] >= cfg.min_position_usdc and p["shares"] > 0:
            p["avg_price"] = p["usdc"] / p["shares"]
            p["tx_hashes"] = sorted(p["tx_hashes"])
            out.append(p)
    return sorted(out, key=lambda p: (p["condition_id"], p["wallet"], p["token_id"]))


def _recent_buys(
    data_api: DataApiClient, batch: list[str], *, start: datetime, cfg: WatchConfig, result: WatchResult
) -> list[dict[str, Any]]:
    """Buys in `batch` since `start`, newest first; stops at the first older row."""
    start_ts = int(start.timestamp()) if start.tzinfo else int((start - datetime(1970, 1, 1)).total_seconds())
    rows: list[dict[str, Any]] = []
    walk = data_api.iter_trades(
        condition=batch, side="BUY", min_cash=cfg.min_trade_usdc, refresh=True, max_pages=cfg.max_pages_per_batch
    )
    try:
        for row in walk:
            if int(row["timestamp"]) < start_ts:
                break
            rows.append(row)
    except Truncated:
        result.truncated_batches += 1
    return rows


def run_watch(
    con: duckdb.DuckDBPyConnection,
    gamma: GammaClient,
    data_api: DataApiClient,
    watch: LoadedWatch,
    frame: FrameConfig,
    *,
    now: datetime,
    max_markets: int | None = None,
) -> WatchResult:
    cfg, out = watch.config, WatchResult()
    rows: dict[str, dict[str, Any]] = {}
    listing = gamma.iter_markets(
        closed=False, end_date_min=now.date().isoformat(),
        end_date_max=(now + timedelta(days=cfg.ends_within_days)).date().isoformat(),
        volume_num_min=frame.min_volume_shares, refresh=True,
    )  # fmt: skip
    for row in listing:
        out.listed += 1
        reason = in_scope(row, now=now, cfg=cfg, frame=frame)
        cid = (row.get("conditionId") or "").lower()
        if reason or not cid:
            out.skipped[reason or "no condition id"] = out.skipped.get(reason or "no condition id", 0) + 1
            continue
        rows.setdefault(cid, row)
    ids = sorted(rows)[:max_markets] if max_markets else sorted(rows)
    out.in_scope = len(ids)

    start = now - timedelta(hours=cfg.window_hours)
    fills: list[dict[str, Any]] = []
    for i in range(0, len(ids), MAX_IDS_PER_REQUEST):
        out.batches += 1
        fills.extend(_recent_buys(data_api, ids[i : i + MAX_IDS_PER_REQUEST], start=start, cfg=cfg, result=out))
    out.fills = len(fills)

    positions = aggregate(fills, cfg)
    out.qualifying = len(positions)
    if positions:
        db.upsert_markets(con, [market_from_gamma(rows[c]) for c in sorted({p["condition_id"] for p in positions})])
    before = con.execute("SELECT count(*) FROM watch_entries").fetchone()[0]
    for p in positions:
        con.execute(
            "INSERT OR IGNORE INTO watch_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [entry_id(p["wallet"], p["condition_id"], p["token_id"]), p["wallet"], p["condition_id"],
             p["token_id"], p["outcome"], now, p["first_buy"], p["last_buy"], p["usdc"], p["shares"],
             p["avg_price"], p["n_trades"], p["tx_hashes"], to_utc_naive(rows[p["condition_id"]].get("endDate")),
             cfg.version, watch.config_hash],
        )  # fmt: skip
    out.new_entries = con.execute("SELECT count(*) FROM watch_entries").fetchone()[0] - before

    # Look up outcomes for every watched market that has not resolved yet.
    pending = [r[0] for r in con.execute(
        """SELECT DISTINCT e.condition_id FROM watch_entries e LEFT JOIN markets m USING (condition_id)
           WHERE m.winning_outcome_index IS NULL ORDER BY 1"""
    ).fetchall()]  # fmt: skip
    if pending:
        ingest_markets(con, gamma, data_api, pending, refresh=True)
        out.refreshed_markets = len(pending)

    con.execute(
        "INSERT OR REPLACE INTO watch_runs VALUES (?, ?, ?, ?)",
        [now, watch.config_hash, watch.yaml_text, json.dumps(out.stats())],
    )
    return out


def watch_entries(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Every entry with its market and, once resolved, whether it won."""
    rows = con.execute(
        """
        SELECT e.*, m.question, m.slug, m.event_slug, m.resolved_at,
               CASE WHEN m.winning_outcome_index IS NULL THEN NULL
                    ELSE e.token_id = m.token_ids[m.winning_outcome_index + 1] END AS won
        FROM watch_entries e LEFT JOIN markets m USING (condition_id)
        ORDER BY e.first_seen DESC, e.usdc DESC
        """
    ).fetchall()
    cols = [d[0] for d in con.description]
    return [dict(zip(cols, r, strict=True)) for r in rows]


def track_record(entries: list[dict[str, Any]], reps: int = 1000, seed: int = 0) -> dict[str, Any]:
    """Resolved entries: wins against price-implied wins, with a market-level 90% interval."""
    done = [e for e in entries if e["won"] is not None]
    out: dict[str, Any] = {
        "entries": len(entries), "open": len(entries) - len(done), "resolved": len(done),
        "markets_resolved": len({e["condition_id"] for e in done}),
        "wins": sum(1 for e in done if e["won"]), "implied_wins": sum(e["avg_price"] for e in done),
        "lift": None, "lift_90": None,
    }  # fmt: skip
    if done and out["implied_wins"] > 0:
        out["lift"] = out["wins"] / out["implied_wins"]
        per_market = by_market(done)
        boot = MarketBootstrap([(sorted(per_market), 1.0)], reps, seed)
        out["lift_90"] = lift_interval(boot.totals([per_market]))
    return out


def _market_rows(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries grouped per market: what the public page shows (no wallets)."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in entries:
        groups.setdefault(e["condition_id"], []).append(e)
    out = []
    for cid, es in groups.items():
        shares = sum(e["shares"] for e in es)
        out.append({
            "condition_id": cid, "question": es[0]["question"] or cid,
            "market_end": es[0]["market_end"].strftime("%Y-%m-%d %H:%M") if es[0]["market_end"] else "",
            "resolved_at": es[0]["resolved_at"].strftime("%Y-%m-%d") if es[0]["resolved_at"] else "",
            "first_seen": min(e["first_seen"] for e in es).strftime("%Y-%m-%d"),
            "positions": len(es), "usdc": sum(e["usdc"] for e in es),
            "avg_price": sum(e["usdc"] for e in es) / shares if shares else 0.0,
            "outcomes": ", ".join(sorted({str(e["outcome"] or "?") for e in es})),
            "wins": sum(1 for e in es if e["won"]), "implied": sum(e["avg_price"] for e in es),
        })  # fmt: skip
    return out


def export_watch_page(con: duckdb.DuckDBPyConnection, out_dir: Path | str, watch: LoadedWatch, *, now: datetime) -> Path:
    """Write the public watch page (index.html) and its data (watch.json), market level only."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    entries = watch_entries(con)
    t = track_record(entries)
    open_rows = sorted(_market_rows([e for e in entries if e["won"] is None]), key=lambda m: (m["market_end"], -m["usdc"]))
    done_rows = sorted(_market_rows([e for e in entries if e["won"] is not None]),
                       key=lambda m: m["resolved_at"], reverse=True)  # fmt: skip
    env = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "ui" / "templates"), autoescape=select_autoescape(["html"])
    )
    html = env.get_template("site_watch.html").render(
        cfg=watch.config, config_hash=watch.config_hash, t=t, open_markets=open_rows,
        resolved_markets=done_rows, updated=now.strftime("%Y-%m-%d %H:%M"),
    )  # fmt: skip
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(html)
    data = {"updated": now.isoformat(), "config_hash": watch.config_hash, "config_version": watch.config.version,
            "track_record": t, "open_markets": open_rows, "resolved_markets": done_rows}  # fmt: skip
    (out / "watch.json").write_text(json.dumps(data, indent=1, default=str))
    return out / "index.html"
