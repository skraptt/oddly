"""On-disk cache of raw API responses.

Every response body is stored, gzipped, together with the exact request that
produced it and when it was fetched. A request that is already cached is never
sent again unless the caller asks for a refresh. This is what makes every
alert reproducible from stored raw data.

Profile display fields that some Data API rows carry (name, bio, avatar) are
dropped before storage: the tool keeps wallets as bare addresses.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROFILE_FIELDS = frozenset(
    {"name", "pseudonym", "bio", "profile_image", "profile_image_optimized", "profileImage"}
)


def strip_profile_fields(body: Any) -> Any:
    """Remove wallet profile fields from every object in a response body."""
    if isinstance(body, dict):
        return {k: strip_profile_fields(v) for k, v in body.items() if k not in PROFILE_FIELDS}
    if isinstance(body, list):
        return [strip_profile_fields(x) for x in body]
    return body


def request_key(url: str, params: dict[str, Any] | None) -> str:
    """Stable key for a request: URL plus params sorted, None values dropped."""
    clean = sorted((k, str(v)) for k, v in (params or {}).items() if v is not None)
    return hashlib.sha256(json.dumps([url, clean]).encode()).hexdigest()


class RawCache:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    def _path(self, url: str, key: str) -> Path:
        parts = urlsplit(url)
        endpoint = parts.path.strip("/").replace("/", "_") or "root"
        return self.root / parts.netloc / endpoint / f"{key}.json.gz"

    def get(self, url: str, params: dict[str, Any] | None) -> Any | None:
        path = self._path(url, request_key(url, params))
        if not path.exists():
            return None
        with gzip.open(path, "rt") as f:
            return json.load(f)["body"]

    def put(self, url: str, params: dict[str, Any] | None, body: Any) -> Path:
        key = request_key(url, params)
        path = self._path(url, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "url": url,
            "params": {k: v for k, v in (params or {}).items() if v is not None},
            "fetched_at": datetime.now(UTC).isoformat(),
            "body": body,
        }
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt") as f:
            json.dump(record, f)
        tmp.replace(path)
        return path
