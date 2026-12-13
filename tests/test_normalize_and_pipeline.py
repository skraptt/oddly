from datetime import datetime

from oddly.ingest.normalize import (
    market_from_gamma,
    resolved_at_from_resolution,
    to_utc_naive,
    trade_from_data_api,
)
from oddly.ingest.pipeline import ingest_market_trades, ingest_markets
from oddly.models import Side, TradeSource
from tests.conftest import CONDITION, load_fixture


def test_timestamp_parsing():
    assert to_utc_naive(0) == datetime(1970, 1, 1)
    assert to_utc_naive("2024-11-15 03:38:45+00") == datetime(2024, 11, 15, 3, 38, 45)
    assert to_utc_naive("2025-01-01T02:00:00+02:00") == datetime(2025, 1, 1, 0, 0)
    assert to_utc_naive("2020-11-04T00:00:00Z") == datetime(2020, 11, 4)


def test_trade_from_data_api():
    row = load_fixture("data_api_trades_page1.json")["data"][0]
    t = trade_from_data_api(row)
    assert t.source is TradeSource.DATA_API
    assert t.side is Side.BUY and t.outcome == "No" and t.outcome_index == 1
    assert t.price == 0.002 and t.size == 500.0 and t.notional_usdc == 1.0
    assert t.timestamp == datetime(2024, 11, 15, 1, 59, 14)
    assert t.role == "taker"
    assert t.trade_id == trade_from_data_api(dict(row)).trade_id  # deterministic


def test_unlabelled_outcome_sentinel_becomes_null():
    row = dict(load_fixture("data_api_trades_page1.json")["data"][0], outcome_index=999)
    assert trade_from_data_api(row).outcome_index is None


def test_market_from_gamma_resolved_yes():
    m = market_from_gamma(load_fixture("gamma_markets_by_condition.json")[0])
    assert m.condition_id == CONDITION
    assert m.outcomes == ["Yes", "No"] and len(m.token_ids) == 2
    assert m.winning_outcome == "Yes" and m.winning_outcome_index == 0
    assert m.resolved_at == datetime(2024, 11, 15, 3, 38, 45)  # closedTime fallback
    assert m.event_slug == "who-will-trump-nominate-for-homeland-security-secretary"


def test_no_winner_for_open_or_split_markets():
    row = load_fixture("gamma_markets_by_condition.json")[0]
    assert market_from_gamma(dict(row, closed=False)).winning_outcome is None
    assert market_from_gamma(dict(row, outcomePrices='["0.5", "0.5"]')).winning_outcome is None


def test_resolution_time_from_question_keyed_row():
    row = load_fixture("data_api_resolutions.json")["data"][0]
    assert resolved_at_from_resolution(row) == datetime(2024, 11, 15, 2, 32, 1)
    assert resolved_at_from_resolution(dict(row, status="proposed")) is None
    assert resolved_at_from_resolution(
        {"status": "resolved", "resolved_at": "2024-11-15T02:00:00Z"}
    ) == datetime(2024, 11, 15, 2)


def test_pipeline_end_to_end(con, clients):
    data_api, gamma = clients
    assert ingest_markets(con, gamma, data_api, [CONDITION]) == 1
    offered, inserted = ingest_market_trades(con, data_api, CONDITION)
    assert (offered, inserted) == (6, 6)
    assert con.execute(
        "SELECT count(*) FROM ingest_coverage WHERE scope = 'market' AND key = ?", [CONDITION.lower()]
    ).fetchone() == (1,)
    # Re-running inserts nothing new and sends no request (all cached).
    assert ingest_market_trades(con, data_api, CONDITION) == (6, 0)

    winner, resolved_at = con.execute(
        "SELECT winning_outcome, resolved_at FROM markets WHERE condition_id = ?", [CONDITION]
    ).fetchone()
    assert winner == "Yes"
    assert resolved_at == datetime(2024, 11, 15, 2, 32, 1)  # from /v2/resolutions, not closedTime

    longshot = con.execute("""
        SELECT count(*) FROM trades t JOIN markets m USING (condition_id)
        WHERE t.side = 'BUY' AND t.price < 0.2 AND t.outcome = m.winning_outcome
    """).fetchone()[0]
    assert longshot == 0  # the cheap buys in this fixture were on the losing side

    n_wallets, vol = con.execute(
        "SELECT count(*), round(sum(total_volume_usdc), 2) FROM wallets"
    ).fetchone()
    assert n_wallets >= 1 and vol > 0


def test_identical_fills_in_one_tx_keep_distinct_ids(con):
    from oddly.ingest.pipeline import _insert

    row = load_fixture("data_api_trades_page1.json")["data"][0]
    assert _insert(con, [row, dict(row)]) == (2, 2)
    # The same two rows seen again (e.g. from the wallet feed) add nothing.
    assert _insert(con, [dict(row), dict(row)]) == (2, 0)


def test_wallet_history_coverage_only_when_complete(con, clients):
    from oddly.ingest.pipeline import ingest_wallet_trades

    data_api, _ = clients
    assert ingest_wallet_trades(con, data_api, "0xAbC", max_pages=1)[2] is False
    assert con.execute("SELECT count(*) FROM ingest_coverage").fetchone()[0] == 0
    offered, _, complete = ingest_wallet_trades(con, data_api, "0xAbC")
    assert complete and offered == 6
    assert con.execute("SELECT key FROM ingest_coverage WHERE scope = 'wallet'").fetchall() == [("0xabc",)]
