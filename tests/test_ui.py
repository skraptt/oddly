import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from oddly import db
from oddly.backtest import run_rules
from oddly.rules import RunWindow, load_rules
from oddly.ui.app import create_app
from oddly.ui.chart import Marker, VLine, downsample, price_chart
from oddly.ui.site import Source, export_site
from tests.rule_fixtures import NO, market, trade, wallet

M = "0x" + "cc" * 32
R = datetime(2025, 6, 10, 18)


def _build_db(path):
    con = db.connect(path)
    market(con, M, winner=0, resolved_at=R, question='Will Trump say "Tariff" at the rally?')
    for i in range(20):  # price path below the threshold, then the announcement
        trade(con, M, wallet(f"bg{i}"), R - timedelta(days=3, hours=-i), usdc=50, price=0.08)
    trade(con, M, wallet("late"), R - timedelta(hours=5), usdc=3000, price=0.05)
    trade(con, M, wallet("noside"), R - timedelta(hours=4), usdc=300, price=0.9, token=NO)
    run_rules(con, load_rules(), RunWindow())
    con.close()
    return path


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(_build_db(tmp_path / "ui.duckdb")))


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


def test_static_export_masks_wallets_and_links_relatively(tmp_path):
    path = _build_db(tmp_path / "ui.duckdb")
    out = tmp_path / "site"
    story = tmp_path / "story.yaml"
    (tmp_path / "chart.png").write_bytes(b"png")
    story.write_text("headline: Did someone know?\nstats: [{value: 3.8M, label: trades}]\n"
                     "findings: [{big: 0.27x, title: Late, text: lose}]\nchart: {src: chart.png, alt: lift}\n")
    res = export_site([Source("demo", path)], out, links={"GitHub": "https://example.org"}, story_path=story)
    assert res == {"alerts": 1, "markets": 1, "cards": 1}
    landing = (out / "index.html").read_text()
    alerts = (out / "alerts.html").read_text()
    alert = next((out / "alerts").glob("*.html")).read_text()
    market = (out / "markets" / f"{M}.html").read_text()
    for page in (landing, alerts, alert, market):
        assert wallet("late") not in page and "htmx.min.js" not in page and 'href="/' not in page
        assert "insider" not in page.lower()
    for page in (alerts, alert, market):
        assert "w-" in page and "requires review" in page
    # Landing: story, one card with its sparkline and plain numbers, linked to the alert page.
    assert "Did someone know?" in landing and "3.8M" in landing and 'src="img/chart.png"' in landing
    assert (out / "img" / "chart.png").exists()
    assert 'class="spark"' in landing and "at 5¢" in landing and "won ✓" in landing and "3k</b>USDC in" in landing
    assert 'href="alerts/' in landing and "needs human review" in landing
    assert 'class="toggle"' in landing and "Bought 3k USDC of Yes at 5¢" in landing  # simple view
    assert "Priced as about 1 in 20. Most bets like this lose." in landing  # base rate next to a win
    assert f'href="markets/{M}.html"' in alerts and 'href="../markets/' in alert
    assert 'href="../alerts.html?wallet=w-' in market and 'href="../alerts.html">' in alert
    assert "https://example.org" in alerts and "https://example.org" in landing and "<svg" in alert
    # Same pseudonym on every page; unmasked export keeps the address.
    late = re.search(r'wallet=(w-[0-9a-f]{8})', alerts).group(1)
    assert late in alert and late in market
    export_site([Source("demo", path)], out, mask=False)
    assert wallet("late") in (out / "alerts.html").read_text()
    assert "Flagged Polymarket activity, explained." in (out / "index.html").read_text()  # no story: defaults
