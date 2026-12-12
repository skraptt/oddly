"""Common rule interface.

A rule reads the normalized tables and returns `Alert`s. Every alert carries
evidence a person can read without the code: a one-line summary, the thresholds
that applied, the measured values, the score factors, and every trade involved.
Alerts are deterministic: the same data and config give the same alert ids.
"""

from __future__ import annotations

import hashlib
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

import duckdb
from pydantic import BaseModel, ConfigDict

from pmad.models import Alert


class RuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    version: str


@dataclass(frozen=True)
class RunWindow:
    """Restricts which activity a rule looks at. None means unbounded."""

    start: datetime | None = None
    end: datetime | None = None
    condition_ids: tuple[str, ...] | None = None


class Rule(ABC):
    rule_id: ClassVar[str]
    config_model: ClassVar[type[RuleConfig]]

    def __init__(self, config: RuleConfig):
        self.config = config

    @abstractmethod
    def run(self, con: duckdb.DuckDBPyConnection, window: RunWindow) -> list[Alert]: ...

    def make_alert(
        self,
        *,
        market_id: str,
        wallets: list[str],
        trade_ids: list[str],
        score: float,
        evidence: dict[str, Any],
    ) -> Alert:
        wallets = sorted(set(wallets))
        trade_ids = sorted(set(trade_ids))
        key = "|".join([self.rule_id, self.config.version, market_id, *wallets, *trade_ids])
        evidence = {
            "rule_id": self.rule_id,
            "rule_version": self.config.version,
            "thresholds": self.config.model_dump(exclude={"enabled", "version"}),
            **evidence,
        }
        return Alert(
            alert_id=hashlib.sha1(key.encode()).hexdigest()[:20],
            rule_id=self.rule_id,
            rule_version=self.config.version,
            market_id=market_id,
            wallets=wallets,
            trade_ids=trade_ids,
            score=round(score, 4),
            evidence=evidence,
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )


def log_scale(value: float, threshold: float, saturation: float) -> float:
    """0 at `threshold`, 1 at `saturation` and above, log-linear in between."""
    if value <= threshold:
        return 0.0
    if value >= saturation:
        return 1.0
    return math.log(value / threshold) / math.log(saturation / threshold)


def linear_down(value: float, limit: float) -> float:
    """1 at 0, 0 at `limit`: smaller values are more unusual."""
    if limit <= 0:
        return 0.0
    return max(0.0, min(1.0, 1.0 - value / limit))


def window_sql(window: RunWindow, ts_column: str, cond_column: str) -> tuple[str, list[Any]]:
    """SQL predicate (always starts with AND) and params for a RunWindow."""
    parts, params = [], []
    if window.start is not None:
        parts.append(f"{ts_column} >= ?")
        params.append(window.start)
    if window.end is not None:
        parts.append(f"{ts_column} < ?")
        params.append(window.end)
    if window.condition_ids:
        parts.append(f"{cond_column} IN (SELECT unnest(?))")
        params.append([c.lower() for c in window.condition_ids])
    return "".join(f" AND {p}" for p in parts), params


def trades_evidence(con: duckdb.DuckDBPyConnection, trade_ids: list[str]) -> list[dict[str, Any]]:
    """The trades behind an alert, in time order, as plain dicts."""
    rows = con.execute(
        """SELECT trade_id, tx_hash, timestamp, side, outcome, token_id, price, size,
                  round(size * price, 2) AS notional_usdc, role, source
           FROM trades WHERE trade_id IN (SELECT unnest(?)) ORDER BY timestamp, trade_id""",
        [trade_ids],
    )
    cols = [d[0] for d in rows.description]
    return [dict(zip(cols, r, strict=True)) for r in rows.fetchall()]
