from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.medium

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
STEP_NAME = "Run the derived TPC consumer smoke suites on the native backend"


def _step_arguments() -> list[str]:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["native-datagen-parity"]["steps"]
    run = next(step["run"] for step in steps if step.get("name") == STEP_NAME)
    return shlex.split(run)


def test_consumer_step_collects_tests_from_every_listed_suite() -> None:
    arguments = _step_arguments()
    marker = arguments[len(arguments) - 1 - arguments[::-1].index("-m") + 1]
    files = [argument for argument in arguments if argument.endswith(".py")]
    assert len(files) == 7
    missing = []
    for file in files:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-m", marker, file],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if not any(line.startswith(file) for line in result.stdout.splitlines()):
            missing.append(file)
    assert not missing
