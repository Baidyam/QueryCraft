from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = ROOT / "tests" / "fixtures" / "olist_sample"
EVAL_PATH = ROOT / "eval" / "seed_questions.jsonl"
GLOSSARY_PATH = ROOT / "semantic" / "glossary.yaml"


# Integration tests TRUNCATE and reload tables, so they use their own TEST_*
# URLs and never the ADMIN/READER URLs of your development database.
# `make test-integration` starts the throwaway `db-test` container and sets them.


def _env_or_skip(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} not set; run `make test-integration` (uses a throwaway database)")
    return value


@pytest.fixture(scope="session")
def admin_url() -> str:
    return _env_or_skip("TEST_ADMIN_DATABASE_URL")


@pytest.fixture(scope="session")
def reader_url() -> str:
    return _env_or_skip("TEST_READER_DATABASE_URL")


@pytest.fixture(scope="session")
def loaded_sample(admin_url: str) -> dict[str, int]:
    """Load the CI sample once per test session."""
    from querycraft.loader import load_dataset

    return load_dataset(admin_url, SAMPLE_DIR)


@pytest.fixture
def reader_conn(reader_url: str, loaded_sample: dict[str, int]) -> Iterator[Any]:
    from querycraft.db import connect

    with connect(reader_url) as conn:
        yield conn
