"""One stamp per stage per sheet. A stage is skipped when its stamp matches the inputs and parameters."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .fsutil import replace_retry

VERSION = 1  # bump when a stage's output format changes


def code_hash(*paths: Path) -> str:
    """Short hash of source files (line endings normalised), put in a stage's params so that
    changing e.g. prepare.py invalidates prepared output without a manual VERSION bump."""
    h = hashlib.sha256()
    for p in paths:
        h.update(p.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:12]


def param_hash(params: dict) -> str:
    return hashlib.sha256(json.dumps({"v": VERSION, **params}, sort_keys=True).encode()).hexdigest()[:16]


def read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def matches(path: Path, params: dict) -> bool:
    s = read(path)
    return bool(s) and s.get("params") == param_hash(params)


def write(path: Path, params: dict, extra: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"params": param_hash(params), "inputs": params, **(extra or {})}, indent=1, sort_keys=True), encoding="utf-8")
    replace_retry(tmp, path)
