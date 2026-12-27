from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from scripts.changed_slow_tests import _NATIVE_PARITY, changed_tests
from tests.unit.scripts.test_changed_slow_tests import run
from tests.unit.scripts.test_tested_merge_base import commit, git

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_only_self_triggering_parity_files_are_excluded(tmp_path: Path, monkeypatch, capsys) -> None:
    workflow = Path(__file__).resolve().parents[3] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    steps = jobs["ci-paths"]["steps"]
    flags = next(step["run"] for step in steps if step.get("id") == "path-flags")
    rule = next(line for line in flags.splitlines() if "then native_datagen_parity=true" in line)
    trigger = re.compile(rule.split("'")[1])
    targets = {
        arg
        for step in jobs["native-datagen-parity"]["steps"]
        for arg in step.get("run", "").split()
        if arg.startswith("tests/") and arg.endswith(".py")
    }
    assert targets
    git(tmp_path, "init", "-qb", "develop")
    base = commit(tmp_path, "README", "base")
    for name in targets:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    git(tmp_path, "add", "tests")
    git(tmp_path, "commit", "-qm", "Change parity tests")
    monkeypatch.chdir(tmp_path)
    excluded = targets - set(changed_tests(base))
    assert excluded == _NATIVE_PARITY == {name for name in targets if trigger.search(name)}
    output = capsys.readouterr().out.splitlines()
    for name in excluded:
        assert any(name in line and "native-datagen-parity" in line for line in output)


def test_restored_local_suites_run_and_skipped_files_have_reasons(tmp_path: Path) -> None:
    git(tmp_path, "init", "-qb", "develop")
    base = commit(tmp_path, "README", "base")
    local = (
        "tests/integration/test_joinorder_full_archive.py",
        "tests/unit/generators/test_sf1_measurement.py",
        "tests/unit/test_canary_impact_live_full_tree.py",
        "tests/integration/validation/test_sampling_live.py",
        "tests/integration/core/test_tpcdi_polars_delta_visibility.py",
    )
    for name in local:
        source = "import pytest\n@pytest.mark.slow\ndef test_local(): pass\n"
        if "tpcdi" in name:
            source += "pytestmark = pytest.mark.tpcdi\n"
        if name.endswith("test_joinorder_full_archive.py"):
            source += (
                "@pytest.fixture\ndef archive_dir(): raise RuntimeError('unexpected download')\n"
                "@pytest.mark.slow\ndef test_download(archive_dir): pass\n"
            )
        commit(tmp_path, name, source)
    skipped = {
        "tests/unit/test_large_resource_heavy.py": "resource_heavy",
        "tests/integration/worktree/test_batch_loop_e2e.py": "batch-loop-e2e",
        "tests/integration/tuning/test_tuning_liveness_e2e.py": "tuning-liveness",
        "tests/system/test_other.py": "outside",
    }
    for name in skipped:
        commit(tmp_path, name, "raise RuntimeError('unexpected collection')\n")
    commit(tmp_path, "tests/unit/test_regular.py", "def test_regular(): assert False\n")
    for name, marker in (
        ("tests/unit/test_external_live.py", "live_postgresql"),
        ("tests/integration/core/test_tpcdi_etl_staging_staging_output.py", "resource_heavy"),
    ):
        source = f"import pytest\n@pytest.mark.slow\n@pytest.mark.{marker}\ndef test_external(): assert False\n"
        commit(tmp_path, name, source)
        skipped[name] = "no local slow"
    result = run(tmp_path, base)
    assert result.returncode == 0, result.stdout + result.stderr
    for name in local:
        assert result.stdout.count(f"{name}::test_local PASSED") == 1
    skipped["tests/unit/test_regular.py"] = "no local slow"
    skipped[f"{local[0]}::test_download"] = "requires IMDb archive"
    for name, reason in skipped.items():
        assert any(f"Skip {name}: {reason}" in line for line in result.stdout.splitlines()), result.stdout
