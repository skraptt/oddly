"""Normalized records. All timestamps are naive UTC datetimes.

Wallets are pseudonymous on-chain addresses (lowercase hex). Nothing here
holds, or is meant to hold, any off-chain identity.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class TradeSource(StrEnum):
    DATA_API = "data_api"
    ENVIO_BACKFILL = "envio_backfill"


def _lower_hex(v: str | None) -> str | None:
    return v.lower() if isinstance(v, str) else v


class Market(BaseModel):
    """One binary/categorical market, keyed by its on-chain condition id."""

    condition_id: str
    gamma_id: str | None = None
    question: str | None = None
    slug: str | None = None
    category: str | None = None
    event_slug: str | None = None
    outcomes: list[str] = Field(default_factory=list)
    token_ids: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    end_date: datetime | None = None
    closed: bool | None = None
    resolved_at: datetime | None = None
    winning_outcome: str | None = None
    winning_outcome_index: int | None = None

    @field_validator("condition_id")
    @classmethod
    def _lowercase_hex(cls, v: str) -> str:
        return _lower_hex(v)


class Trade(BaseModel):
    """One wallet's side of one fill (or of one aggregate taker order in the backfill)."""

    trade_id: str
    source: TradeSource
    tx_hash: str
    condition_id: str | None
    token_id: str
    wallet: str
    side: Side
    outcome: str | None = None
    outcome_index: int | None = None
    price: float = Field(ge=0, le=1)
    size: float = Field(ge=0, description="Shares (outcome tokens), never USD")
    timestamp: datetime
    role: str | None = Field(default=None, description="'maker', 'taker' or None when unknown")

    @field_validator("wallet", "tx_hash", "condition_id")
    @classmethod
    def _lowercase_hex(cls, v: str | None) -> str | None:
        return _lower_hex(v)

    @property
    def notional_usdc(self) -> float:
        return self.size * self.price

    @staticmethod
    def make_id(*parts: Any) -> str:
        """Deterministic id from the fields that identify a fill row."""
        h = hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()
        return h[:20]


class Wallet(BaseModel):
    """Derived from stored trades; see the `wallets` view in the database."""

    wallet: str
    first_seen: datetime
    last_seen: datetime
    markets_traded: int
    n_trades: int
    total_volume_usdc: float
    realized_pnl_usdc: float | None = None


class Alert(BaseModel):
    """A flagged pattern that requires human review. Never a finding of wrongdoing."""

    alert_id: str
    rule_id: str
    rule_version: str
    market_id: str
    wallets: list[str]
    trade_ids: list[str]
    score: float
    evidence: dict[str, Any]
    created_at: datetime
