from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.scripts.test_tested_merge_base import commit, git

pytestmark = [pytest.mark.unit, pytest.mark.slow]


def run(repo: Path, base: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scripts.changed_slow_tests", base],
        cwd=repo,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3])},
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_only_changed_local_slow_cases_execute(tmp_path: Path) -> None:
    git(tmp_path, "init", "-qb", "develop")
    fail = "import pytest\n@pytest.mark.slow\ndef test_broken(): assert False\n"
    commit(tmp_path, "tests/unit/test_untouched.py", fail)
    commit(tmp_path, "tests/unit/test_old.py", fail)
    commit(tmp_path, "tests/unit/test_removed.py", fail)
    base = commit(tmp_path, "tests/unit/test_mixed.py", fail)
    git(tmp_path, "rm", "tests/unit/test_removed.py")
    git(tmp_path, "mv", "tests/unit/test_old.py", "tests/unit/renamed_test.py")
    git(tmp_path, "commit", "-qm", "Move tests")
    commit(
        tmp_path,
        "tests/integration/core/test_tpcdi_dataframe_family_scale.py",
        "raise RuntimeError('needs services')\n",
    )
    commit(
        tmp_path,
        "tests/integration/with spaces/test_source.py",
        "import pytest\nfrom pathlib import Path\npytestmark = pytest.mark.slow\n"
        "def test_source(): Path('source-ran').touch()\n",
    )
    commit(
        tmp_path,
        "tests/unit/test_mixed.py",
        "import pytest\nfrom pathlib import Path\n"
        "def test_regular(): Path('unexpected').touch()\n"
        "@pytest.mark.slow\n"
        "@pytest.mark.parametrize('value', ['local', pytest.param('unexpected', marks=pytest.mark.live_postgresql)])\n"
        "def test_local(value): Path(value).touch()\n"
        "@pytest.mark.slow\n@pytest.mark.resource_heavy\ndef test_heavy(): Path('unexpected').touch()\n"
        "@pytest.mark.slow\n@pytest.mark.allow_network(reason='external')\ndef test_network(): Path('unexpected').touch()\n",
    )
    result = run(tmp_path, base)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "renamed_test.py::test_broken" in result.stdout
    assert "test_untouched.py" not in result.stdout
    assert (tmp_path / "source-ran").is_file()
    assert (tmp_path / "local").is_file()
    assert not (tmp_path / "unexpected").exists()


def test_empty_selection_is_not_a_fallback_and_collection_errors_fail(tmp_path: Path) -> None:
    git(tmp_path, "init", "-qb", "develop")
    base = commit(tmp_path, "tests/unit/test_existing.py", "raise RuntimeError('unchanged')\n")
    assert run(tmp_path, base).returncode == 0
    commit(tmp_path, "tests/unit/test_regular.py", "def test_regular(): assert False\n")
    assert run(tmp_path, base).returncode == 0
    commit(tmp_path, "tests/unit/test_import.py", "raise RuntimeError('failed import')\n")
    result = run(tmp_path, base)
    assert result.returncode != 0
    assert "RuntimeError: failed import" in result.stdout
