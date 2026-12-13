"""Load config/sources.yaml into typed settings."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCES = PROJECT_ROOT / "config" / "sources.yaml"


class ApiSettings(BaseModel):
    base_url: str
    min_interval_seconds: float = 0.25
    page_size: int = 500
    max_retries: int = 5
    condition_ids_per_request: int = 50


class CacheSettings(BaseModel):
    raw_dir: Path = Path("data/raw")


class DatabaseSettings(BaseModel):
    path: Path = Path("data/oddly.duckdb")


class BackfillSettings(BaseModel):
    source: str
    exchange_addresses: list[str] = Field(default_factory=list)
    usdc_decimals: int = 6


class Sources(BaseModel):
    data_api: ApiSettings
    gamma_api: ApiSettings
    cache: CacheSettings = CacheSettings()
    database: DatabaseSettings = DatabaseSettings()
    backfill: BackfillSettings


def load_sources(path: Path | str = DEFAULT_SOURCES) -> Sources:
    with open(path) as f:
        return Sources.model_validate(yaml.safe_load(f))
