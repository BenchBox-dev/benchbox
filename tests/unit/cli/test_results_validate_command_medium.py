from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.cli.test_results_validate_command import _failing, _payload

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestRepositoryScript:
    def test_script_runs_the_same_command(self, tmp_path: Path):
        path = _failing(tmp_path)
        script = REPO_ROOT / "_project" / "scripts" / "validate_results.py"

        completed = subprocess.run(
            [sys.executable, str(script), str(path), "--json"], capture_output=True, text=True, check=False
        )

        assert completed.returncode == 5
        assert json.loads(completed.stdout) == _payload(str(path), "--json")
