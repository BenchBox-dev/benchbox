from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_DEDICATED_SUITES = (
    "tests/integration/core/test_tpcdi",
    "tests/integration/worktree/",
    "tests/integration/test_joinorder_full_archive.py",
    "tests/integration/tuning/test_tuning_liveness_e2e.py",
    "tests/unit/generators/test_sf1_measurement.py",
    "tests/unit/test_canary_impact_live_full_tree.py",
)


def changed_tests(base: str) -> list[str]:
    paths = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "--diff-filter=AM", "-z", base, "HEAD", "--", "tests"]
    )
    selected = []
    for entry in paths.split(b"\0"):
        name = os.fsdecode(entry)
        if not name.startswith(("tests/unit/", "tests/integration/")) or name.startswith(_DEDICATED_SUITES):
            continue
        path = Path(name)
        if not (path.match("test_*.py") or path.match("*_test.py")):
            continue
        if path.name.endswith(("_live.py", "_resource_heavy.py")) or path.is_symlink() or not path.is_file():
            continue
        selected.append(name)
    return selected


class LocalTests:
    @staticmethod
    def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
        selected, excluded = [], []
        for item in items:
            if any(mark.name.startswith("live_") for mark in item.iter_markers()):
                excluded.append(item)
            else:
                selected.append(item)
        if excluded:
            config.hook.pytest_deselected(items=excluded)
            items[:] = selected


def main(base: str) -> int:
    targets = changed_tests(base)
    if not targets:
        print("No changed local test files.")
        return 0
    markers = (
        "slow and not (stress or resource_heavy or performance or quarantine or allow_network "
        "or docker_integration or e2e_cloud or tpcdi)"
    )
    status = pytest.main(
        ["-m", markers, "-n", "0", "--timeout=120", "--tb=short", "-v", *targets], plugins=[LocalTests()]
    )
    if status == pytest.ExitCode.NO_TESTS_COLLECTED:
        print("No local slow cases in the changed files.")
        return 0
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
