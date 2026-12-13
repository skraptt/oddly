"""Read-only queries behind the dashboard. No writes, no external calls."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import duckdb

from oddly.scoring.market_risk import assess_markets


def _rows(cur) -> list[dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def runs(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    return _rows(con.execute(
        "SELECT run_id, started_at, config_hash, n_alerts, n_trades, params FROM rule_runs ORDER BY started_at DESC"
    ))  # fmt: skip


def rule_ids(con: duckdb.DuckDBPyConnection) -> list[str]:
    return [r[0] for r in con.execute("SELECT DISTINCT rule_id FROM alerts ORDER BY 1").fetchall()]


@dataclass
class AlertFilter:
    run_id: str | None = None
    rule_id: str | None = None
    min_score: float = 0.0
    q: str = ""
    wallet: str = ""
    market_id: str | None = None
    limit: int = 50
    offset: int = 0


def list_alerts(con: duckdb.DuckDBPyConnection, f: AlertFilter) -> tuple[list[dict[str, Any]], int]:
    where, params = ["a.score >= ?"], [f.min_score]
    if f.run_id:
        where.append("json_extract_string(a.evidence, '$.run_id') = ?")
        params.append(f.run_id)
    if f.rule_id:
        where.append("a.rule_id = ?")
        params.append(f.rule_id)
    if f.q:
        where.append("(m.question ILIKE ? OR a.market_id ILIKE ?)")
        params += [f"%{f.q}%", f"%{f.q}%"]
    if f.wallet:
        where.append("list_contains(a.wallets, ?)")
        params.append(f.wallet.lower())
    if f.market_id:
        where.append("a.market_id = ?")
        params.append(f.market_id)
    sql = f"""
        FROM alerts a LEFT JOIN markets m ON m.condition_id = a.market_id
        WHERE {" AND ".join(where)}
    """
    total = con.execute(f"SELECT count(*) {sql}", params).fetchone()[0]
    rows = _rows(con.execute(
        f"""SELECT a.alert_id, a.rule_id, a.rule_version, a.market_id, a.wallets, a.score, a.created_at,
                   m.question, m.slug,
                   json_extract_string(a.evidence, '$.summary') AS summary,
                   TRY_CAST(json_extract(a.evidence, '$.anomaly_score') AS DOUBLE) AS anomaly_score,
                   json_extract_string(a.evidence, '$.market_risk.category') AS risk_category,
                   TRY_CAST(json_extract(a.evidence, '$.market_risk.score') AS DOUBLE) AS risk_score
            {sql} ORDER BY a.score DESC, a.alert_id LIMIT ? OFFSET ?""",
        [*params, f.limit, f.offset],
    ))  # fmt: skip
    return rows, total


def get_alert(con: duckdb.DuckDBPyConnection, alert_id: str) -> dict[str, Any] | None:
    rows = _rows(con.execute("SELECT * FROM alerts WHERE alert_id = ?", [alert_id]))
    if not rows:
        return None
    a = rows[0]
    a["evidence"] = json.loads(a["evidence"])
    return a


def get_market(con: duckdb.DuckDBPyConnection, condition_id: str) -> dict[str, Any] | None:
    rows = _rows(con.execute("SELECT * FROM markets WHERE condition_id = ?", [condition_id]))
    return rows[0] if rows else None


def market_risk(con: duckdb.DuckDBPyConnection, cfg, condition_id: str) -> dict[str, Any] | None:
    return assess_markets(con, cfg, [condition_id])[condition_id] if cfg is not None else None


def trades(con: duckdb.DuckDBPyConnection, trade_ids: list[str], limit: int = 500) -> list[dict[str, Any]]:
    return _rows(con.execute(
        """SELECT trade_id, tx_hash, condition_id, wallet, timestamp, side, outcome, outcome_index, token_id, price, size,
                  round(size * price, 2) AS usdc, role
           FROM trades WHERE trade_id IN (SELECT unnest(?)) ORDER BY timestamp, trade_id LIMIT ?""",
        [trade_ids, limit],
    ))  # fmt: skip


def market_complete(con: duckdb.DuckDBPyConnection, condition_id: str) -> bool:
    """Whether the market's whole trade flow is loaded (see rules.base.build_complete_markets)."""
    from oddly.rules.base import build_complete_markets

    table = build_complete_markets(con)
    return con.execute(f"SELECT count(*) FROM {table} WHERE condition_id = ?", [condition_id]).fetchone()[0] > 0


def top_buyers(con: duckdb.DuckDBPyConnection, condition_id: str, limit: int = 20) -> list[dict[str, Any]]:
    return _rows(con.execute(
        """SELECT wallet, outcome, round(sum(size * price), 2) AS usdc, round(sum(size * price) / sum(size), 4) AS avg_price,
                  count(*) AS trades, min(timestamp) AS first_buy, max(timestamp) AS last_buy
           FROM trades WHERE condition_id = ? AND side = 'BUY'
           GROUP BY wallet, outcome ORDER BY usdc DESC LIMIT ?""",
        [condition_id, limit],
    ))  # fmt: skip


def market_stats(con: duckdb.DuckDBPyConnection, condition_id: str) -> dict[str, Any]:
    return _rows(con.execute(
        """SELECT count(*) AS trades, count(DISTINCT wallet) AS wallets, round(sum(size * price), 2) AS usdc,
                  min(timestamp) AS first_trade, max(timestamp) AS last_trade
           FROM trades WHERE condition_id = ?""",
        [condition_id],
    ))[0]  # fmt: skip


def price_series(
    con: duckdb.DuckDBPyConnection,
    market: dict[str, Any],
    start: datetime | None = None,
    end: datetime | None = None,
    min_usdc: float = 10.0,
) -> list[tuple[datetime, float]]:
    """Price of the market's first outcome over time, from trades of either
    outcome (binary: 1 - price of the other), ignoring dust trades."""
    token0 = market["token_ids"][0] if market.get("token_ids") else None
    rows = con.execute(
        """SELECT timestamp,
                  CASE WHEN token_id = ? OR outcome_index = 0 THEN price ELSE 1 - price END AS p
           FROM trades
           WHERE condition_id = ? AND size * price >= ?
             AND (CAST(? AS TIMESTAMP) IS NULL OR timestamp >= CAST(? AS TIMESTAMP))
             AND (CAST(? AS TIMESTAMP) IS NULL OR timestamp <= CAST(? AS TIMESTAMP))
           ORDER BY timestamp, trade_id""",
        [token0, market["condition_id"], min_usdc, start, start, end, end],
    ).fetchall()
    return [(t, float(p)) for t, p in rows]


def chart_window(times: list[datetime], pad_days: float = 3.0) -> tuple[datetime, datetime] | None:
    if not times:
        return None
    pad = timedelta(days=pad_days)
    return min(times) - pad, max(times) + pad
