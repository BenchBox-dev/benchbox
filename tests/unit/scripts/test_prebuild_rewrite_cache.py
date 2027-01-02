from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "prebuild_rewrite_cache.py"


@pytest.fixture
def clean_env() -> dict[str, str]:
    dropped = {"PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_") and name not in dropped}
    return env | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}


def _collect(root: Path, env: dict[str, str]) -> None:
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q"]
    collected = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
    assert collected.returncode == 0, collected.stdout + collected.stderr


def _cached(root: Path) -> dict[str, Path]:
    return {path.name.split(".")[0]: path for path in root.rglob("__pycache__/*-pytest-*.pyc")}


def test_pytest_reuses_the_prebuilt_files_and_would_write_the_same_bytes(
    tmp_path: Path, clean_env: dict[str, str]
) -> None:
    root = tmp_path.resolve()
    (root / "sub").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "conftest.py").write_text("LIMIT = 2\n", encoding="utf-8")
    (root / "test_one.py").write_text("def test_one():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    (root / "sub" / "two_test.py").write_text("def test_two():\n    assert [1] == [1]\n", encoding="utf-8")

    command = [sys.executable, str(SCRIPT), str(root)]
    built = subprocess.run(command, cwd=root, env=clean_env, capture_output=True, text=True, check=False)
    assert built.returncode == 0, built.stderr
    assert "3 of 3 test files cached" in built.stdout
    prebuilt = _cached(root)
    assert set(prebuilt) == {"conftest", "test_one", "two_test"}
    stamps = {name: path.stat().st_mtime_ns for name, path in prebuilt.items()}
    content = {name: path.read_bytes() for name, path in prebuilt.items()}

    _collect(root, clean_env)
    assert {name: path.stat().st_mtime_ns for name, path in _cached(root).items()} == stamps

    for path in prebuilt.values():
        path.unlink()
    _collect(root, clean_env)
    assert {name: path.read_bytes() for name, path in _cached(root).items()} == content


def test_the_script_loads_no_project_code(tmp_path: Path, clean_env: dict[str, str]) -> None:
    (tmp_path / "test_one.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    command = [sys.executable, "-X", "importtime", str(SCRIPT), str(tmp_path)]
    result = subprocess.run(command, cwd=REPO_ROOT, env=clean_env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    imported = {line.rsplit("|", 1)[-1].strip().split(".")[0] for line in result.stderr.splitlines() if "|" in line}
    assert "_pytest" in imported
    assert imported.isdisjoint({"benchbox", "_benchbox_pytest_xdist_safety", "xdist", "tests"})
