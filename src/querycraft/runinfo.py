"""What produced an answer: code version, prompt and glossary fingerprints.

Stored with every audit row and eval run, so any answer can be traced back to
the exact code, prompt and business definitions that produced it.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from functools import lru_cache
from pathlib import Path


def fingerprint(data: str | bytes) -> str:
    """Short, stable content hash (first 12 hex chars of SHA-256)."""
    raw = data.encode() if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()[:12]


def file_fingerprint(path: str | Path) -> str:
    return fingerprint(Path(path).read_bytes())


def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()


@lru_cache(maxsize=1)
def git_sha() -> str:
    """GIT_SHA env (set in containers/CI) or the local checkout's commit."""
    return os.environ.get("GIT_SHA") or _git("rev-parse", "--short=12", "HEAD") or "unknown"


@lru_cache(maxsize=1)
def git_dirty() -> bool | None:
    """True if the checkout has uncommitted changes (None if unknown)."""
    if os.environ.get("GIT_SHA"):
        return False
    status = _git("status", "--porcelain")
    return None if status is None else bool(status)
