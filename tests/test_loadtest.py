"""The load test harness: its statistics, and a tiny end-to-end run so it
doesn't rot (the real runs are recorded in docs/LOADTEST.md)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.conftest import ROOT


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("loadtest", ROOT / "scripts" / "loadtest.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["loadtest"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_percentiles_use_nearest_rank() -> None:
    lt = _module()
    values = [i / 100 for i in range(1, 101)]  # 0.01 .. 1.00
    assert lt.percentile(values, 50) == 0.5
    assert lt.percentile(values, 95) == 0.95
    assert lt.percentile(values, 99) == 0.99
    assert lt.percentile([], 95) == 0.0
    assert lt.percentile([0.3], 99) == 0.3


def test_refuses_to_run_without_the_throwaway_database(monkeypatch: pytest.MonkeyPatch) -> None:
    lt = _module()
    for name in ("TEST_ADMIN_DATABASE_URL", "TEST_READER_DATABASE_URL", "TEST_REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit, match="TEST_ADMIN_DATABASE_URL"):
        lt.target_settings(5, 100)


@pytest.mark.integration
def test_tiny_run_end_to_end(tmp_path: Path, loaded_sample: dict[str, int]) -> None:
    import os
    import subprocess

    if not os.environ.get("TEST_REDIS_URL"):
        pytest.skip("TEST_REDIS_URL not set; run `make test-integration`")
    script = str(ROOT / "scripts" / "loadtest.py")
    args = ["--users", "3", "--seconds", "1.5", "--llm-ms", "50", "--port", "8811"]
    cmd = [sys.executable, script, *args, "--out", str(tmp_path)]
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)  # noqa: S603
    assert run.returncode == 0, run.stderr[-2000:]
    report = json.loads(next(tmp_path.glob("*.json")).read_text())
    by = {r["scenario"]: r for r in report["results"]}
    assert set(by) == {"cached", "uncached", "burst"}
    assert all(r["errors"] == {} and r["ok"] == r["requests"] > 0 for r in by.values())
    assert by["cached"]["computed"] == 0 and by["uncached"]["computed"] > 0
    assert by["burst"]["computed"] == 1  # single-flight
