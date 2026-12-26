"""Load config/sources.yaml into typed settings."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field

PACKAGE_DIR = Path(__file__).resolve().parent
BUNDLED_CONFIG = PACKAGE_DIR / "defaults"  # config/*.yaml, copied in when the wheel is built
_CHECKOUT = PACKAGE_DIR.parents[1]
IN_CHECKOUT = (_CHECKOUT / "pyproject.toml").is_file() and (_CHECKOUT / "config").is_dir()

# Where config/ overrides and data/ live: the repository in a source checkout, the working
# directory for an installed package (in Docker: the mounted /work).
PROJECT_ROOT = _CHECKOUT if IN_CHECKOUT else Path.cwd()

CONFIG_FILES = ("sources.yaml", "rules.yaml", "frame.yaml", "known_cases.yaml", "watch.yaml")


def config_file(name: str) -> Path:
    """config/<name> under PROJECT_ROOT if present (a checkout, or `oddly init`), else the bundled default."""
    local = PROJECT_ROOT / "config" / name
    return local if local.is_file() else BUNDLED_CONFIG / name


def init_config(target: Path) -> list[Path]:
    """Copy the bundled defaults into target/config for editing; never overwrite a file."""
    out = target / "config"
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name in CONFIG_FILES:
        dest = out / name
        if not dest.exists():
            dest.write_text(config_file(name).read_text())
            written.append(dest)
    return written


DEFAULT_SOURCES = config_file("sources.yaml")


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
