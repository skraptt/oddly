import json
from datetime import datetime, timedelta

import pytest
import yaml

from oddly import db
from oddly.backtest import build_report, render_markdown, run_rules, write_report
from oddly.rules import DEFAULT_RULES, REGISTRY, RunWindow, load_rules
from tests.rule_fixtures import background, market, trade, wallet

A, B = "0x" + "a1" * 32, "0x" + "b2" * 32
R = datetime(2025, 6, 10, 18)


@pytest.fixture
def scenario(con):
    # Market A ("Yes" wins at R): one fresh-wallet position and one late long-shot buy.
    market(con, A, winner=0, resolved_at=R, question="Will A happen?")
    background(con, A, R - timedelta(days=20))
    trade(con, A, wallet("fresh"), R - timedelta(days=2), usdc=3000, price=0.3)
    trade(con, A, wallet("late"), R - timedelta(hours=4), usdc=2000, price=0.05)
    # Market B ("No" wins): an ordinary large position that lost, for the baseline.
    market(con, B, winner=1, resolved_at=R, question="Will B happen?")
    trade(con, B, wallet("bg0"), R - timedelta(days=3), usdc=1500, price=0.6)
    trade(con, B, wallet("bg1"), R - timedelta(hours=6), usdc=800, price=0.15)  # long shot, lost
    # "late" has traded for months, so only the pre-resolution rule applies to it.
    trade(con, B, wallet("late"), R - timedelta(days=60), usdc=50, price=0.5)
    for n in ("fresh", "late"):
        db.record_coverage(con, "wallet", wallet(n), "data_api", datetime(1970, 1, 1), datetime(2026, 1, 1))
    return con


def test_shipped_rules_config_loads():
    loaded = load_rules()
    assert {r.rule_id for r in loaded.rules} == set(REGISTRY)
    assert len(loaded.config_hash) == 16


def test_config_errors_are_loud(tmp_path):
    spec = yaml.safe_load(DEFAULT_RULES.read_text())
    spec["rules"]["fresh_wallet_single_market"]["max_wallet_age_dayz"] = 3
    bad = tmp_path / "rules.yaml"
    bad.write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="max_wallet_age_dayz"):
        load_rules(bad)
    spec = {"rules": {"no_such_rule": {"version": "1"}}}
    bad.write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="no_such_rule"):
        load_rules(bad)


def test_disabled_rules_are_skipped(tmp_path):
    spec = yaml.safe_load(DEFAULT_RULES.read_text())
    spec["rules"]["pre_resolution_concentration"]["enabled"] = False
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(spec))
    assert "pre_resolution_concentration" not in [r.rule_id for r in load_rules(path).rules]


def test_run_stores_alerts_and_config(scenario):
    loaded = load_rules()
    result = run_rules(scenario, loaded, RunWindow())
    assert result.per_rule == {
        "fresh_wallet_single_market": 1, "pre_resolution_concentration": 1,
        "improbable_accuracy": 0, "coordinated_wallets": 0,
    }  # fmt: skip
    stored = scenario.execute("SELECT rule_id, wallets, evidence FROM alerts ORDER BY rule_id").fetchall()
    assert [(r[0], r[1]) for r in stored] == [
        ("fresh_wallet_single_market", [wallet("fresh")]),
        ("pre_resolution_concentration", [wallet("late")]),
    ]
    assert json.loads(stored[0][2])["run_id"] == result.run_id
    yaml_text, n_alerts = scenario.execute(
        "SELECT config_yaml, n_alerts FROM rule_runs WHERE run_id = ?", [result.run_id]
    ).fetchone()
    assert yaml_text == DEFAULT_RULES.read_text() and n_alerts == 2

    # Re-running the stored config on the same data reproduces the same alerts.
    again = run_rules(scenario, load_rules(), RunWindow())
    assert {a.alert_id for a in again.alerts} == {a.alert_id for a in result.alerts}
    assert scenario.execute("SELECT count(*) FROM alerts").fetchone()[0] == 2


def test_report_calibration_and_tables(scenario, tmp_path):
    loaded = load_rules()
    result = run_rules(scenario, loaded, RunWindow())
    report = build_report(scenario, loaded, result)

    fresh = report["calibration"]["fresh_wallet_single_market"]
    assert fresh["flagged"]["positions"] == 1 and fresh["flagged"]["wins"] == 1
    assert fresh["flagged"]["lift"] == pytest.approx(1 / 0.3)
    # Baseline: positions >= 1,000 USDC: fresh (won @0.3), late (won @0.05), bg0 (lost @0.6).
    assert fresh["baseline"]["positions"] == 3 and fresh["baseline"]["wins"] == 2

    late = report["calibration"]["pre_resolution_concentration"]
    assert late["flagged"]["wins"] == late["flagged"]["positions"] == 1
    # Baseline: long shots >= 500 USDC within 48h, either side: late (won), bg1 (lost).
    assert late["baseline"]["positions"] == 2 and late["baseline"]["wins"] == 1

    assert [m["condition_id"] for m in report["top_markets"]] == [A]
    assert report["top_markets"][0]["wallets"] == 2
    assert {w["wallet"] for w in report["top_wallets"]} == {wallet("fresh"), wallet("late")}

    md = render_markdown(report)
    assert "requires human review" in md and "Will A happen?" in md
    assert "insider" not in md.lower()

    path = write_report(tmp_path / "r", report, result)
    assert path.exists()
    alerts = json.loads((tmp_path / "r" / "alerts.json").read_text())
    assert len(alerts) == 2 and alerts[0]["score"] >= alerts[1]["score"]


def test_empty_run_still_reports(con):
    loaded = load_rules()
    result = run_rules(con, loaded, RunWindow())
    report = build_report(con, loaded, result)
    assert result.alerts == [] and report["top_markets"] == []
    assert "Alerts per rule" in render_markdown(report)


def test_cli_backtest(scenario, tmp_path, monkeypatch, capsys):
    from oddly import cli

    db_path = tmp_path / "x.duckdb"
    file_con = db.connect(db_path)
    for table in ("markets", "trades", "ingest_coverage"):
        rows = scenario.execute(f"SELECT * FROM {table}").fetchall()
        marks = ", ".join("?" for _ in rows[0])
        file_con.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    file_con.close()
    cli.main(["--db", str(db_path), "backtest", "--out", str(tmp_path / "rep"), "--only", "pre_resolution_concentration"])
    out = capsys.readouterr().out
    assert "pre_resolution_concentration: 1 alerts" in out
    assert "fresh_wallet_single_market" not in out
    assert (tmp_path / "rep" / "report.md").exists()
