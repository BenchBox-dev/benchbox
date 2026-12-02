from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from tests.unit.core.results.test_integrity_validator import _make_valid_tpch_result

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _failing(directory: Path, name: str = "bad.json") -> Path:
    payload = _make_valid_tpch_result()
    del payload["queries"]
    return _write(directory / name, payload)


def _validate(*args: str):
    return CliRunner().invoke(cli, ["results", "validate", *args])


def _payload(*args: str) -> Any:
    return json.loads(_validate(*args).stdout)


class TestRepositoryScript:
    def test_script_runs_the_same_command(self, tmp_path: Path):
        path = _failing(tmp_path)
        script = REPO_ROOT / "_project" / "scripts" / "validate_results.py"

        completed = subprocess.run(
            [sys.executable, str(script), str(path), "--json"], capture_output=True, text=True, check=False
        )

        assert completed.returncode == 5
        assert json.loads(completed.stdout) == _payload(str(path), "--json")
