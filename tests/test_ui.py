from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from pmad import db
from pmad.backtest import run_rules
from pmad.rules import RunWindow, load_rules
from pmad.ui.app import create_app
from pmad.ui.chart import Marker, VLine, downsample, price_chart
from tests.rule_fixtures import NO, market, trade, wallet

M = "0x" + "cc" * 32
R = datetime(2025, 6, 10, 18)


@pytest.fixture
def client(tmp_path):
    path = tmp_path / "ui.duckdb"
    con = db.connect(path)
    market(con, M, winner=0, resolved_at=R, question='Will Trump say "Tariff" at the rally?')
    for i in range(20):  # price path below the threshold, then the announcement
        trade(con, M, wallet(f"bg{i}"), R - timedelta(days=3, hours=-i), usdc=50, price=0.08)
    trade(con, M, wallet("late"), R - timedelta(hours=5), usdc=3000, price=0.05)
    trade(con, M, wallet("noside"), R - timedelta(hours=4), usdc=300, price=0.9, token=NO)
    run_rules(con, load_rules(), RunWindow())
    con.close()
    return TestClient(create_app(path))


def test_alert_list_defaults_to_latest_run_and_filters(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "requires human review" in r.text and "pre_resolution_concentration" in r.text
    assert "speaker_mentions" in r.text
    part = client.get("/alerts", params={"rule_id": "coordinated_wallets"}, headers={"HX-Request": "true"})
    assert "<html" not in part.text and "No alerts match" in part.text
    assert "1 alert" in client.get("/alerts", params={"wallet": wallet("late")}).text


def test_alert_detail_explains_itself(client):
    row = client.get("/").text
    alert_id = row.split('href="/alerts/')[1].split('"')[0]
    r = client.get(f"/alerts/{alert_id}")
    assert r.status_code == 200
    for text in ("Why this score", "Market outcome risk: 0.90", "Thresholds", "<svg", "deciding time", "Trades (1)"):
        assert text in r.text
    assert "insider" not in r.text.lower()


def test_market_view_and_404s(client):
    r = client.get(f"/markets/{M}")
    assert r.status_code == 200 and "Largest buyers" in r.text and "Only some wallets" not in r.text
    assert client.get("/alerts/nope").status_code == 404
    assert client.get("/markets/0xnope").status_code == 404


def test_chart_downsample_keeps_extremes_and_escapes_labels():
    t0 = datetime(2025, 1, 1)
    series = [(t0 + timedelta(minutes=i), 0.5) for i in range(5000)]
    series[2500] = (series[2500][0], 0.99)
    small = downsample(series, 300)
    assert len(small) <= 400 and max(p for _, p in small) == 0.99
    svg = price_chart(series[:10], markers=[Marker(t0, 0.5, "<b>")], vlines=[VLine(t0, "x&y")])
    assert "&lt;b&gt;" in svg and "x&amp;y" in svg and "<b>" not in svg
