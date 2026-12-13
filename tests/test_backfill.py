"""Backfill loader on synthetic parquet files shaped like the Envio dataset.

Scenario (C1 resolves Yes; tokens 111 = Yes, 222 = No):

- block 100, tx 0xa: taker T buys 300 Yes @ 0.10 from makers M1 (100) and M2 (200).
  Logs: M1's fill, M2's fill, and the aggregate for T's order (taker = exchange).
- block 101, tx 0xb: "mint" match. Taker T2 buys 50 No @ 0.60 against maker M3
  buying 50 Yes @ 0.40. Nobody sells; inverting M3's log would wrongly give T2 a
  Yes sale. The aggregate log gives T2's real side.
- a zero-amount log that must be dropped.
- December: one fill in C2 (unresolved), stored with DECIMAL amounts, not strings.
"""

from datetime import date, datetime

import duckdb
import pytest

from oddly.ingest.backfill import month_range, run_backfill

EXCHANGE = "0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e"
C1 = "0x" + "c1" * 32
C2 = "0x" + "c2" * 32
T, T2, M1, M2, M3, M4 = (f"0x{c * 40}" for c in "abcdef")
TS_NOV = 1731600000  # 2024-11-14 16:00:00 UTC
TS_DEC = 1733400000  # 2024-12-05 12:00:00 UTC


def _write(con, sql: str, path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY ({sql}) TO '{path}' (FORMAT parquet)")


@pytest.fixture
def envio_dir(tmp_path):
    root = tmp_path / "envio"
    c = duckdb.connect()
    _write(c, f"""
        SELECT * FROM (VALUES
            ('111', '{C1}', 0::BIGINT), ('222', '{C1}', 1::BIGINT),
            ('333', '{C2}', 0::BIGINT), ('444', '{C2}', 1::BIGINT)
        ) t(id, condition, outcomeIndex)""", root / "position.parquet")
    _write(c, f"""
        SELECT * FROM (VALUES
            ('111', '{C1}', NULL::BIGINT, 'Will X happen?', 'will-x', '["Yes", "No"]', '', '', '', '2024-11-30T00:00:00Z'),
            ('222', '{C1}', NULL::BIGINT, 'Will X happen?', 'will-x', '["Yes", "No"]', '', '', '', '2024-11-30T00:00:00Z'),
            ('333', '{C2}', NULL::BIGINT, 'Will Y happen?', 'will-y', '["Yes", "No"]', '', '', '', '')
        ) t(id, condition, outcomeIndex, marketName, marketSlug, outcomes, description, image, startDate, endDate)
    """, root / "market_data.parquet")  # fmt: skip
    _write(c, f"""
        SELECT * FROM (VALUES
            ('{C1}', ['1', '0']::DECIMAL(38,0)[]),
            ('{C2}', []::DECIMAL(38,0)[])
        ) t(id, payoutNumerators)""", root / "condition.parquet")
    nov = [
        # id, tx, ts, maker, taker, makerAssetId, takerAssetId, makerAmt, takerAmt
        ("100_1", "0xA", TS_NOV, M1, T, "111", "0", "100000000", "10000000"),
        ("100_2", "0xA", TS_NOV, M2, T, "111", "0", "200000000", "20000000"),
        ("100_3", "0xA", TS_NOV, T, EXCHANGE.upper().replace("0X", "0x"), "0", "111", "30000000", "300000000"),
        ("101_1", "0xB", TS_NOV + 60, M3, T2, "0", "111", "20000000", "50000000"),
        ("101_2", "0xB", TS_NOV + 60, T2, EXCHANGE, "0", "222", "30000000", "50000000"),
        ("102_1", "0xC", TS_NOV + 120, M1, T, "111", "0", "0", "0"),
    ]  # fmt: skip
    values = ", ".join(
        f"('{i}', '{tx}', {ts}, '{mk}', '{tk}', '{ma}', '{ta}', '{mamt}', '{tamt}', '0')"
        for i, tx, ts, mk, tk, ma, ta, mamt, tamt in nov
    )
    cols = "id, transactionHash, timestamp, maker, taker, makerAssetId, takerAssetId, makerAmountFilled, takerAmountFilled, fee"
    _write(c, f"SELECT * FROM (VALUES {values}) t({cols})", root / "order_filled/year=2024/month=11.parquet")
    _write(c, f"""
        SELECT '200_1' AS id, '0xd' AS transactionHash, {TS_DEC}::INTEGER AS timestamp,
               '{M4}' AS maker, '{EXCHANGE}' AS taker, '0' AS makerAssetId, '333' AS takerAssetId,
               5000000::DECIMAL(38,0) AS makerAmountFilled, 25000000::DECIMAL(38,0) AS takerAmountFilled,
               0::DECIMAL(38,0) AS fee
    """, root / "order_filled/year=2024/month=12.parquet")  # fmt: skip
    c.close()
    return root


def _trades(con):
    return {
        r[0]: r[1:]
        for r in con.execute("""
            SELECT trade_id, wallet, side, token_id, outcome, round(price, 6), size, role, condition_id, timestamp
            FROM trades ORDER BY trade_id""").fetchall()
    }


def test_month_range():
    assert month_range(date(2024, 11, 20), date(2025, 1, 2)) == [(2024, 11), (2024, 12), (2025, 1)]


def test_backfill_rows_sides_and_roles(con, envio_dir):
    res = run_backfill(con, str(envio_dir), date(2024, 11, 1), date(2024, 11, 30), [EXCHANGE])
    assert res.months == ["2024-11"]
    assert res.trades_offered == 5 and res.trades_inserted == 5  # zero-amount log dropped
    t = _trades(con)

    assert t["envio:100_1"][:7] == (M1, "SELL", "111", "Yes", 0.1, 100.0, "maker")
    assert t["envio:100_2"][:7] == (M2, "SELL", "111", "Yes", 0.1, 200.0, "maker")
    # Taker's order, from the aggregate log: one BUY of 300 Yes @ 0.10.
    assert t["envio:100_3"][:7] == (T, "BUY", "111", "Yes", 0.1, 300.0, "taker")
    # Mint match: both sides buy. T2 buys No, M3 buys Yes.
    assert t["envio:101_1"][:7] == (M3, "BUY", "111", "Yes", 0.4, 50.0, "maker")
    assert t["envio:101_2"][:7] == (T2, "BUY", "222", "No", 0.6, 50.0, "taker")
    assert t["envio:100_3"][7] == C1
    assert t["envio:100_3"][8] == datetime(2024, 11, 14, 16, 0)

    taker_volume = con.execute(
        "SELECT sum(size * price) FROM trades WHERE role = 'taker' AND condition_id = ?", [C1]
    ).fetchone()[0]
    assert taker_volume == pytest.approx(30 + 30)


def test_backfill_markets_and_winner(con, envio_dir):
    run_backfill(con, str(envio_dir), date(2024, 11, 1), date(2024, 12, 31), [EXCHANGE])
    rows = {
        r[0]: r[1:]
        for r in con.execute(
            "SELECT condition_id, question, outcomes, token_ids, winning_outcome, winning_outcome_index, end_date FROM markets"
        ).fetchall()
    }
    assert rows[C1] == ("Will X happen?", ["Yes", "No"], ["111", "222"], "Yes", 0, datetime(2024, 11, 30))
    assert rows[C2][3:5] == (None, None)  # unresolved: no winner
    # DECIMAL-typed December file is read the same way.
    assert _trades(con)["envio:200_1"][:7] == (M4, "BUY", "333", "Yes", 0.2, 25.0, "taker")


def test_backfill_is_idempotent_and_keeps_enriched_markets(con, envio_dir):
    con.execute(
        "INSERT INTO markets (condition_id, question, category) VALUES (?, 'From Gamma', 'Politics')", [C1]
    )
    run_backfill(con, str(envio_dir), date(2024, 11, 1), date(2024, 11, 30), [EXCHANGE])
    again = run_backfill(con, str(envio_dir), date(2024, 11, 1), date(2024, 11, 30), [EXCHANGE])
    assert again.trades_inserted == 0 and again.markets_inserted == 0
    q, cat, win = con.execute(
        "SELECT question, category, winning_outcome_index FROM markets WHERE condition_id = ?", [C1]
    ).fetchone()
    assert (q, cat, win) == ("From Gamma", "Politics", 0)


def test_backfill_condition_filter(con, envio_dir):
    res = run_backfill(
        con, str(envio_dir), date(2024, 11, 1), date(2024, 12, 31), [EXCHANGE], condition_ids=[C2]
    )
    assert res.trades_inserted == 1
    assert con.execute("SELECT DISTINCT condition_id FROM trades").fetchall() == [(C2,)]
    assert con.execute("SELECT condition_id FROM markets").fetchall() == [(C2,)]
