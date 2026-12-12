import pytest

from tests.conftest import CONDITION


def test_trades_follow_cursor_and_resend_filters(clients, fake_api):
    data_api, _ = clients
    rows = list(data_api.iter_trades(condition=CONDITION))
    assert len(rows) == 6
    trade_reqs = [r for r in fake_api.requests if r.url.path == "/v2/trades"]
    assert len(trade_reqs) == 2
    # Feed cursors carry only the seek anchor: filters must be on every page.
    assert all(r.url.params["condition"] == CONDITION for r in trade_reqs)
    assert "cursor" not in trade_reqs[0].url.params
    assert trade_reqs[1].url.params["cursor"] == fake_api.page1["pagination"]["next_cursor"]
    assert all("offset" not in r.url.params for r in trade_reqs)


def test_second_walk_is_served_from_cache(clients, fake_api):
    data_api, _ = clients
    list(data_api.iter_trades(condition=CONDITION))
    n = len(fake_api.requests)
    assert len(list(data_api.iter_trades(condition=CONDITION))) == 6
    assert len(fake_api.requests) == n


def test_trades_argument_validation(clients):
    data_api, _ = clients
    with pytest.raises(ValueError):
        list(data_api.iter_trades())
    with pytest.raises(ValueError):
        list(data_api.iter_trades(condition=CONDITION, user="0xabc"))
    with pytest.raises(ValueError, match="only honoured with user"):
        list(data_api.iter_trades(condition=CONDITION, start=1))
    with pytest.raises(ValueError, match="at most 20"):
        list(data_api.iter_trades(condition=[f"0x{i}" for i in range(21)]))


def test_wallet_history_sends_start(clients, fake_api):
    data_api, _ = clients
    list(data_api.iter_trades(user="0xabc", start=1))
    assert fake_api.requests[0].url.params["start"] == "1"
    assert fake_api.requests[0].url.params["user"] == "0xabc"


def test_resolutions_are_chunked_by_20(clients, fake_api):
    data_api, _ = clients
    data_api.resolutions([f"0x{i:02x}" for i in range(45)])
    reqs = [r for r in fake_api.requests if r.url.path == "/v2/resolutions"]
    assert [len(r.url.params["condition"].split(",")) for r in reqs] == [20, 20, 5]


def test_gamma_lookup_includes_closed_and_inactive(clients, fake_api):
    _, gamma = clients
    rows = gamma.markets_by_condition([CONDITION])
    assert rows[0]["conditionId"] == CONDITION
    q = fake_api.requests[0].url.params
    assert q["closed"] == "any" and q["active"] == "any"
    assert q.get_list("condition_ids") == [CONDITION]
