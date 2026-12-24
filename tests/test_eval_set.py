import json
from pathlib import Path

import pytest

from querycraft.eval_set import EvalSetError, load_eval_set
from querycraft.semantic import load_glossary
from tests.conftest import EVAL_PATH, GLOSSARY_PATH


def _write(tmp_path: Path, items: list[dict[str, object]]) -> Path:
    path = tmp_path / "eval.jsonl"
    path.write_text("\n".join(json.dumps(i) for i in items) + "\n")
    return path


GOOD = {
    "id": "q001",
    "question": "How many orders?",
    "difficulty": "easy",
    "gold_sql": "SELECT COUNT(*) FROM orders",
}


def test_real_eval_set_is_valid() -> None:
    items = load_eval_set(EVAL_PATH)
    assert len(items) >= 15
    assert any(i.expected_behavior == "clarify" for i in items)


def test_real_glossary_is_valid() -> None:
    glossary = load_glossary(GLOSSARY_PATH)
    assert "revenue" in glossary.terms
    assert "customer_id_trap" in glossary.pitfall_ids


def test_duplicate_ids_rejected(tmp_path: Path) -> None:
    with pytest.raises(EvalSetError, match="duplicate id q001"):
        load_eval_set(_write(tmp_path, [GOOD, GOOD]))


def test_answer_requires_gold_sql(tmp_path: Path) -> None:
    item = {**GOOD, "gold_sql": None}
    with pytest.raises(EvalSetError, match="gold_sql is required"):
        load_eval_set(_write(tmp_path, [item]))


def test_clarify_must_not_have_gold_sql(tmp_path: Path) -> None:
    item = {**GOOD, "expected_behavior": "clarify"}
    with pytest.raises(EvalSetError, match="gold_sql must be empty"):
        load_eval_set(_write(tmp_path, [item]))


def test_unknown_field_and_bad_difficulty_reported_with_line(tmp_path: Path) -> None:
    bad = {**GOOD, "id": "q002", "difficulty": "trivial", "extra": 1}
    with pytest.raises(EvalSetError) as exc:
        load_eval_set(_write(tmp_path, [GOOD, bad]))
    msg = str(exc.value)
    assert "line 2: difficulty" in msg
    assert "line 2: extra" in msg


def test_invalid_json_reported(tmp_path: Path) -> None:
    path = tmp_path / "eval.jsonl"
    path.write_text(json.dumps(GOOD) + "\n{not json\n")
    with pytest.raises(EvalSetError, match="line 2: invalid JSON"):
        load_eval_set(path)


def test_empty_file_rejected(tmp_path: Path) -> None:
    path = tmp_path / "eval.jsonl"
    path.write_text("\n")
    with pytest.raises(EvalSetError, match="no questions"):
        load_eval_set(path)
