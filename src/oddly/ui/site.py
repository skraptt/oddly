"""Static export of the dashboard: plain HTML pages, no server (GitHub Pages).

`oddly export-site` renders the highest-scoring alerts of one or more
databases, every market page they link to, an alert list with client-side
filters (alerts.html), and a visual landing page (index.html): a few headline
numbers and findings from an optional story file, and cards for the most
striking alerts. By default wallet addresses and transaction / trade ids are replaced
by stable pseudonyms (w-1a2b3c4d), so a public demo shows how the tool works
without pointing at any real wallet.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
import yaml

from oddly.rules import DEFAULT_RULES, load_rules
from oddly.ui import queries as Q
from oddly.ui.chart import sparkline
from oddly.ui.pages import alert_context, market_context, short, static_env

ADDRESS = re.compile(r"\b0x[0-9a-fA-F]{40}\b")  # wallets; 64-hex condition ids do not match
ID_KEYS = {"tx_hash": "tx", "trade_id": "t", "trade_ids": "t", "trade_a": "t", "trade_b": "t"}


@dataclass
class Source:
    name: str
    db_path: Path


class Masker:
    """Stable pseudonyms for wallets and transaction / trade ids."""

    def __init__(self, salt: str):
        self.salt = salt

    def token(self, prefix: str, value: str) -> str:
        return f"{prefix}-{hashlib.sha256(f'{self.salt}|{value.lower()}'.encode()).hexdigest()[:8]}"

    def wallet(self, addr: str) -> str:
        return self.token("w", addr)

    def text(self, s: str) -> str:
        return ADDRESS.sub(lambda m: self.wallet(m.group(0)), s)

    def walk(self, v: Any, key: str | None = None) -> Any:
        if key in ID_KEYS:
            prefix = ID_KEYS[key]
            if isinstance(v, list):
                return [self.token(prefix, str(x)) for x in v]
            return self.token(prefix, str(v)) if v is not None else v
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, dict):
            return {k: self.walk(x, k) for k, x in v.items()}
        if isinstance(v, list | tuple):
            return [self.walk(x) for x in v]
        return v


def _identity(v: Any, key: str | None = None) -> Any:
    return v


def _linked_markets(ctx: dict[str, Any]) -> set[str]:
    ev = ctx["ev"]
    ids = {ctx["a"]["market_id"]}
    ids |= {t["condition_id"] for t in ctx["trades"] if t.get("condition_id")}
    ids |= {p["condition_id"] for p in ev.get("positions", [])}
    ids |= {h["condition_id"] for h in ev.get("late_longshots_elsewhere", [])}
    ids |= {m["condition_id"] for p in ev.get("pairs", []) for m in p["shared_markets"]}
    return ids


CARD_RULES = {"pre_resolution_concentration": 9, "coordinated_wallets": 3}  # most cards per rule


def _bought_price(t: dict[str, Any], market: dict[str, Any]) -> Callable[[float], float]:
    """Maps the market's first-outcome price to the price of the outcome `t` bought."""
    token0 = market["token_ids"][0] if market.get("token_ids") else None
    first = t["token_id"] == token0 or t.get("outcome_index") == 0
    return (lambda p: p) if first else (lambda p: 1 - p)


def _card(con: duckdb.DuckDBPyConnection, r: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any] | None:
    """What a landing-page card shows: one line of numbers and a sparkline of
    the price of the outcome the flagged trades bought."""
    market, ev = ctx["market"], ctx["ev"]
    here = [t for t in ctx["trades"] if t["condition_id"] == r["market_id"] and t["side"] == "BUY"]
    if not market or not here:
        return None
    m = ev.get("measured", {})
    to_bought = _bought_price(here[0], market)
    decided = m.get("deciding_time")
    decided = datetime.fromisoformat(str(decided)) if decided else None
    window = Q.chart_window([t["timestamp"] for t in here] + ([decided] if decided else []), pad_days=2)
    series = [(t, to_bought(p)) for t, p in Q.price_series(con, market, *(window or (None, None)))]
    card = {
        "alert_id": r["alert_id"], "rule_id": r["rule_id"], "question": r["question"] or market["question"],
        "risk_category": r["risk_category"], "score": r["score"], "outcome": here[0]["outcome"],
        "won": market.get("winning_outcome") == here[0]["outcome"],
        "spark": sparkline(series, markers=[(t["timestamp"], t["price"]) for t in here], vline=decided,
                           label=f"Price of {here[0]['outcome']}; dots: the flagged trades"),
    }  # fmt: skip
    if r["rule_id"] == "pre_resolution_concentration":
        card |= {
            "cents": round(m["avg_entry_price"] * 100), "usdc": m["position_usdc"], "payout": m["payout_usdc"],
            "hours": m["hours_before_last_buy"],
        }  # fmt: skip
        # The price shown, as odds ("5¢" -> "1 in 20"): the backtest found late long shots win about that often.
        card["one_in"] = round(100 / card["cents"]) if card["cents"] > 0 else None
    else:
        card |= {
            "n_wallets": len(r["wallets"]), "shared_markets": m.get("shared_markets"),
            "gap": m.get("median_gap_seconds"), "usdc": m.get("group_usdc"),
        }  # fmt: skip
    return card


def _pick_cards(rows: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    """The highest-scoring alerts, one per market, at most CARD_RULES per rule."""
    seen, per_rule, picked = set(), {}, []
    for r in rows:
        cap = CARD_RULES.get(r["rule_id"], 0)
        if r["market_id"] in seen or per_rule.get(r["rule_id"], 0) >= cap:
            continue
        seen.add(r["market_id"])
        per_rule[r["rule_id"]] = per_rule.get(r["rule_id"], 0) + 1
        picked.append(r)
        if len(picked) == limit:
            break
    # Long-shot cards lead; a coordinated-wallets card after every three.
    first = [r for r in picked if r["rule_id"] == "pre_resolution_concentration"]
    rest = [r for r in picked if r["rule_id"] != "pre_resolution_concentration"]
    out = []
    while first or rest:
        out += first[:3] + rest[:1]
        first, rest = first[3:], rest[1:]
    return out


def load_story(path: Path | None) -> dict[str, Any]:
    """Headline, numbers and findings for the landing page (see docs/demo/story.yaml).
    Image paths are relative to the story file."""
    if path is None:
        return {}
    story = yaml.safe_load(Path(path).read_text()) or {}
    if story.get("chart", {}).get("src"):
        story["chart"]["path"] = (Path(path).parent / story["chart"]["src"]).resolve()
    return story


def export_site(
    sources: list[Source],
    out: Path,
    *,
    top: int = 150,
    mask: bool = True,
    salt: str = "oddly-demo",
    rules_path: Path | None = None,
    links: dict[str, str] | None = None,
    intro: str = "",
    story_path: Path | None = None,
) -> dict[str, int]:
    """Write the site to `out` (replaced). Returns page counts."""
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    (out / "alerts").mkdir(parents=True)
    (out / "markets").mkdir()
    masker = Masker(salt) if mask else None
    walk: Callable[..., Any] = masker.walk if masker else _identity
    label = masker.wallet if masker else short
    risk_cfg = load_rules(rules_path or DEFAULT_RULES).market_risk
    story = load_story(story_path)

    cons = {s.name: duckdb.connect(str(s.db_path), read_only=True) for s in sources}
    try:
        # 1. The highest-scoring alerts of each source's latest run.
        rows = []
        for s in sources:
            con = cons[s.name]
            runs = Q.runs(con)
            if not runs:
                continue
            found, _ = Q.list_alerts(con, Q.AlertFilter(run_id=runs[0]["run_id"], limit=100_000))
            rows += [r | {"sample": s.name} for r in found]
        rows.sort(key=lambda r: (-r["score"], r["alert_id"]))
        rows = rows[:top]
        exported_alerts = {r["alert_id"] for r in rows}

        # 2. Alert pages, and the markets they link to.
        contexts, wanted = {}, {}
        for r in rows:
            ctx = alert_context(cons[r["sample"]], r["alert_id"], label=label)
            if ctx is None:
                continue
            contexts[r["alert_id"]] = ctx
            for cid in _linked_markets(ctx):
                wanted.setdefault(cid, r["sample"])
        markets = {}
        for cid, name in sorted(wanted.items()):
            ctx = market_context(cons[name], cid, risk_cfg)
            if ctx is not None:
                ctx["rows"] = [x for x in ctx["rows"] if x["alert_id"] in exported_alerts]
                ctx["total"] = len(ctx["rows"])
                markets[cid] = ctx

        # 3. Landing-page cards.
        cards = []
        for r in _pick_cards([r for r in rows if r["alert_id"] in contexts]):
            card = _card(cons[r["sample"]], r, contexts[r["alert_id"]])
            if card:
                cards.append(card)
    finally:
        for con in cons.values():
            con.close()

    env = static_env(set(markets))
    page_common = {"root": "../", "links": links or {}}
    for alert_id, ctx in contexts.items():
        html = env.get_template("alert.html").render(walk(ctx) | page_common)
        (out / "alerts" / f"{alert_id}.html").write_text(html)
    for cid, ctx in markets.items():
        html = env.get_template("market.html").render(walk(ctx) | page_common)
        (out / "markets" / f"{cid}.html").write_text(html)

    rule_ids = sorted({r["rule_id"] for r in rows})
    alerts = env.get_template("site_alerts.html").render(
        rows=walk(rows), rule_ids=rule_ids, root="", links=links or {}, intro=intro, masked=mask,
        samples=[s.name for s in sources],
    )  # fmt: skip
    (out / "alerts.html").write_text(alerts)
    if story.get("chart", {}).get("path"):
        (out / "img").mkdir()
        src = story["chart"]["path"]
        shutil.copy(src, out / "img" / src.name)
        story["chart"]["href"] = f"img/{src.name}"
    landing = env.get_template("site_landing.html").render(
        cards=walk(cards), story=story, n_alerts=len(rows), root="", links=links or {}, masked=mask,
    )  # fmt: skip
    (out / "index.html").write_text(landing)
    (out / ".nojekyll").write_text("")
    return {"alerts": len(contexts), "markets": len(markets), "cards": len(cards)}
