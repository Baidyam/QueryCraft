import json
import shutil
from pathlib import Path

import pytest

from querycraft.cli import main
from querycraft.loader import (
    FULL_DATASET_ROWS,
    MANIFEST_NAME,
    TABLES,
    LoadError,
    expected_row_counts,
    validate_files,
)
from tests.conftest import EVAL_PATH, GLOSSARY_PATH, SAMPLE_DIR


def test_sample_directory_is_valid() -> None:
    validate_files(SAMPLE_DIR)


def test_sample_manifest_overrides_full_counts() -> None:
    counts = expected_row_counts(SAMPLE_DIR)
    assert (
        counts["orders"]
        == json.loads((SAMPLE_DIR / MANIFEST_NAME).read_text())["row_counts"]["orders"]
    )
    assert counts["orders"] != FULL_DATASET_ROWS["orders"]


def test_without_manifest_uses_full_counts(tmp_path: Path) -> None:
    assert expected_row_counts(tmp_path) == FULL_DATASET_ROWS


def test_missing_file_reported(tmp_path: Path) -> None:
    with pytest.raises(LoadError, match=r"missing olist_orders_dataset\.csv"):
        validate_files(tmp_path)


def test_wrong_header_reported(tmp_path: Path) -> None:
    for spec in TABLES:
        shutil.copy(SAMPLE_DIR / spec.filename, tmp_path / spec.filename)
    (tmp_path / "olist_sellers_dataset.csv").write_text("seller_id,city\nabc,x\n")
    with pytest.raises(LoadError, match=r"olist_sellers_dataset\.csv: header"):
        validate_files(tmp_path)


def test_cli_validate_eval_ok() -> None:
    assert main(["validate-eval", "--eval", str(EVAL_PATH), "--glossary", str(GLOSSARY_PATH)]) == 0


def test_cli_validate_eval_bad_file_exits_2(tmp_path: Path) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"id": "x"}\n')
    assert main(["validate-eval", "--eval", str(bad), "--glossary", str(GLOSSARY_PATH)]) == 2


def test_cli_load_without_admin_url_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    from querycraft.config import Settings, get_settings

    get_settings.cache_clear()
    monkeypatch.setattr("querycraft.cli.get_settings", lambda: Settings(_env_file=None))  # type: ignore[call-arg]
    monkeypatch.delenv("ADMIN_DATABASE_URL", raising=False)
    assert main(["load", "--data-dir", str(SAMPLE_DIR)]) == 2
