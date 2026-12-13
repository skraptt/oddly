"""Static export of the dashboard: plain HTML pages, no server (GitHub Pages).

`pmad export-site` renders the highest-scoring alerts of one or more
databases, every market page they link to, and an index with client-side
filters. By default wallet addresses and transaction / trade ids are replaced
by stable pseudonyms (w-1a2b3c4d), so a public demo shows how the tool works
without pointing at any real wallet.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from pmad.rules import DEFAULT_RULES, load_rules
from pmad.ui import queries as Q
from pmad.ui.pages import alert_context, market_context, short, static_env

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


def export_site(
    sources: list[Source],
    out: Path,
    *,
    top: int = 150,
    mask: bool = True,
    salt: str = "pmad-demo",
    rules_path: Path | None = None,
    links: dict[str, str] | None = None,
    intro: str = "",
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
    index = env.get_template("site_index.html").render(
        rows=walk(rows), rule_ids=rule_ids, root="", links=links or {}, intro=intro, masked=mask,
        samples=[s.name for s in sources],
    )  # fmt: skip
    (out / "index.html").write_text(index)
    (out / ".nojekyll").write_text("")
    return {"alerts": len(contexts), "markets": len(markets)}
