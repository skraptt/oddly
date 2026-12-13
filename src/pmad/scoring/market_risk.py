"""Market outcome-risk score.

How plausible is it that a small group knows or decides a market's outcome
before everyone else? Higher for corporate decisions, appointments, awards,
announcements and what a single speaker says; lower for sports results,
weather, prices and published economic data.

v1 is a keyword heuristic, configured in the `market_risk` section of
config/rules.yaml:

- `overrides`: per market, keyed by condition id or slug, with a reason;
- `categories`: tried in order, the first whose pattern matches the question,
  slug or event slug sets the score;
- `default_score` otherwise.

Gamma's category field is empty for most markets, so it is not used. Every
alert records which source, category and pattern produced its market's score,
so an unexpected score is easy to trace and override.

Final alert score = rule (anomaly) score x market outcome-risk score.
"""

from __future__ import annotations

import re
from functools import cached_property
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

FIELDS = ("question", "slug", "event_slug")


class RiskCategory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    score: float = Field(ge=0, le=1)
    description: str = ""
    patterns: list[str]

    @field_validator("patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for p in v:
            try:
                re.compile(p, re.IGNORECASE)
            except re.error as e:
                raise ValueError(f"bad pattern {p!r}: {e}") from e
        return v


class RiskOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")
    score: float = Field(ge=0, le=1)
    reason: str


class MarketRiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    default_score: float = Field(ge=0, le=1)
    categories: list[RiskCategory] = []
    overrides: dict[str, RiskOverride] = {}

    @cached_property
    def _compiled(self) -> list[tuple[RiskCategory, list[re.Pattern]]]:
        return [(c, [re.compile(p, re.IGNORECASE) for p in c.patterns]) for c in self.categories]

    def assess(self, market: dict[str, Any]) -> dict[str, Any]:
        """Score one market (a dict with condition_id, question, slug, event_slug)."""
        for key in (market.get("condition_id"), market.get("slug")):
            if key and key.lower() in self._overrides_lower:
                o = self._overrides_lower[key.lower()]
                return {"score": o.score, "source": "override", "category": None, "reason": o.reason,
                        "version": self.version}  # fmt: skip
        for cat, patterns in self._compiled:
            for f in FIELDS:
                text = market.get(f) or ""
                for p in patterns:
                    if m := p.search(text):
                        return {
                            "score": cat.score, "source": "category", "category": cat.name,
                            "pattern": p.pattern, "field": f, "matched_text": m.group(0),
                            "version": self.version,
                        }  # fmt: skip
        return {"score": self.default_score, "source": "default", "category": None, "version": self.version}

    @cached_property
    def _overrides_lower(self) -> dict[str, RiskOverride]:
        return {k.lower(): v for k, v in self.overrides.items()}


def assess_markets(con, cfg: MarketRiskConfig, condition_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Risk assessment for each stored market id (unknown ids get the default)."""
    rows = con.execute(
        "SELECT condition_id, question, slug, event_slug FROM markets WHERE condition_id IN (SELECT unnest(?))",
        [sorted(set(condition_ids))],
    ).fetchall()
    known = {r[0]: dict(zip(("condition_id", *FIELDS), r, strict=True)) for r in rows}
    return {cid: cfg.assess(known.get(cid, {"condition_id": cid})) for cid in set(condition_ids)}
