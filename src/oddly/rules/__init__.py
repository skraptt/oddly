"""Detection rules: one file per rule, all behind the `Rule` interface."""

from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

from oddly.config import PROJECT_ROOT
from oddly.rules.base import Rule, RuleConfig, RunWindow
from oddly.rules.coordinated import CoordinatedWallets
from oddly.rules.fresh_wallet import FreshWalletSingleMarket
from oddly.rules.improbable_accuracy import ImprobableAccuracy
from oddly.rules.pre_resolution import PreResolutionConcentration
from oddly.scoring.market_risk import MarketRiskConfig

DEFAULT_RULES = PROJECT_ROOT / "config" / "rules.yaml"

REGISTRY: dict[str, type[Rule]] = {
    r.rule_id: r for r in (FreshWalletSingleMarket, PreResolutionConcentration, ImprobableAccuracy, CoordinatedWallets)
}


class LoadedRules:
    def __init__(self, rules: list[Rule], yaml_text: str, market_risk: MarketRiskConfig | None = None):
        self.rules = rules
        self.yaml_text = yaml_text
        self.market_risk = market_risk
        self.config_hash = hashlib.sha256(yaml_text.encode()).hexdigest()[:16]


def load_rules(path: Path | str = DEFAULT_RULES, only: list[str] | None = None) -> LoadedRules:
    """Build enabled rules from rules.yaml. Unknown rule ids or keys are errors."""
    text = Path(path).read_text()
    doc = yaml.safe_load(text)
    unknown_sections = set(doc) - {"rules", "market_risk"}
    if unknown_sections:
        raise ValueError(f"unknown sections in {path}: {sorted(unknown_sections)}")
    spec = doc.get("rules", {})
    risk = MarketRiskConfig.model_validate(doc["market_risk"]) if doc.get("market_risk") else None
    unknown = set(spec) - set(REGISTRY)
    if unknown:
        raise ValueError(f"unknown rule ids in {path}: {sorted(unknown)}")
    rules = []
    for rule_id, raw in spec.items():
        if only and rule_id not in only:
            continue
        cls = REGISTRY[rule_id]
        cfg = cls.config_model.model_validate(raw)
        if cfg.enabled:
            rules.append(cls(cfg))
    return LoadedRules(rules, text, risk)


__all__ = ["REGISTRY", "LoadedRules", "Rule", "RuleConfig", "RunWindow", "load_rules"]
