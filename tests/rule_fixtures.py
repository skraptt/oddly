"""Helpers to build synthetic markets and trades for rule tests."""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import count

from oddly import db
from oddly.models import Market, Side, Trade, TradeSource

_ids = count()
YES, NO = "1001", "1002"


def wallet(name: str) -> str:
    return "0x" + name.encode().hex().ljust(40, "0")[:40]


def market(con, cid: str, *, winner: int | None = 0, resolved_at: datetime | None = None,
           end_date: datetime | None = None, question: str = "Will it happen?",
           complete: bool = True) -> None:  # fmt: skip
    """A binary market. `complete` records its trades as fully loaded (ingest_coverage)."""
    if complete:
        db.record_coverage(con, "market", cid.lower(), "data_api", datetime(1970, 1, 1), datetime(2030, 1, 1))
    db.upsert_markets(con, [Market(
        condition_id=cid, question=question, slug=cid[:10], outcomes=["Yes", "No"],
        token_ids=[YES, NO], closed=winner is not None, resolved_at=resolved_at, end_date=end_date,
        winning_outcome=None if winner is None else ["Yes", "No"][winner], winning_outcome_index=winner,
    )])  # fmt: skip


def trade(con, cid: str, who: str, ts: datetime, *, usdc: float, price: float,
          side: str = "BUY", token: str = YES, role: str = "taker") -> str:  # fmt: skip
    tid = f"t{next(_ids)}"
    db.insert_trades(con, [Trade(
        trade_id=tid, source=TradeSource.DATA_API, tx_hash=f"0x{tid}", condition_id=cid,
        token_id=token, wallet=who, side=Side(side), outcome="Yes" if token == YES else "No",
        outcome_index=0 if token == YES else 1, price=price, size=usdc / price, timestamp=ts, role=role,
    )])  # fmt: skip
    return tid


def background(con, cid: str, start: datetime, n: int = 30, usdc: float = 20.0) -> None:
    """n small taker trades by distinct long-lived wallets, so the market has a median."""
    for i in range(n):
        trade(con, cid, wallet(f"bg{i}"), start + timedelta(minutes=i), usdc=usdc, price=0.5)
