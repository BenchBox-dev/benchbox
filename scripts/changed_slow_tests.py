from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_NATIVE_PARITY = {
    "tests/integration/core/test_tpcdi_native_staging_parity.py",
    "tests/integration/test_native_datagen_backend.py",
    "tests/integration/test_native_derived_consumers.py",
    "tests/integration/test_native_h2odb_vector_search_backend.py",
    "tests/integration/test_native_query_generation.py",
    "tests/integration/test_native_ssb_backend.py",
    "tests/integration/test_native_synthetic_backend.py",
    "tests/integration/test_native_tpch_skew_backend.py",
    "tests/integration/test_tpch_skew_duckdb.py",
}
_DEDICATED_SUITES = {
    **dict.fromkeys(_NATIVE_PARITY, "native-datagen-parity"),
    "tests/integration/worktree/test_batch_loop_e2e.py": "batch-loop-e2e",
    "tests/integration/tuning/test_tuning_liveness_e2e.py": "tuning-liveness",
    "tests/integration/core/test_tpcdi_concurrent_reader_visibility.py": "tpcdi-proof",
    "tests/integration/core/test_tpcdi_dataframe_family_scale.py": "tpcdi-proof",
}


def _skip_reason(name: str, path: Path) -> str | None:
    if not name.startswith(("tests/unit/", "tests/integration/")):
        return "outside unit and integration suites"
    if name in _DEDICATED_SUITES:
        return _DEDICATED_SUITES[name]
    if name.startswith("tests/integration/core/test_tpcdi"):
        return "TPC-DI service/resource requirements; no dedicated job triggered"
    if path.name.endswith("_live.py"):
        return "live service"
    if path.name.endswith("_resource_heavy.py"):
        return "resource_heavy suite"
    if path.is_symlink() or not path.is_file():
        return "symlink or not a regular file"
    return None


def changed_tests(base: str) -> list[str]:
    paths = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "--diff-filter=AM", "-z", base, "HEAD", "--", "tests"]
    )
    selected = []
    for entry in paths.split(b"\0"):
        name = os.fsdecode(entry)
        path = Path(name)
        if not (path.match("test_*.py") or path.match("*_test.py")):
            continue
        if reason := _skip_reason(name, path):
            print(f"Skip {name}: {reason}")
            continue
        selected.append(name)
    return selected


class LocalTests:
    def __init__(self, targets: list[str]) -> None:
        self.targets = targets

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        selected = {item.path for item in session.items}
        for name in self.targets:
            if Path(name).absolute() not in selected:
                print(f"Skip {name}: no local slow cases selected")

    @staticmethod
    def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
        selected, excluded = [], []
        for item in items:
            if item.path.name == "test_joinorder_full_archive.py" and "archive_dir" in item.fixturenames:
                print(f"Skip {item.nodeid}: requires IMDb archive download")
                excluded.append(item)
            elif any(mark.name.startswith("live_") for mark in item.iter_markers()):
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
        ["-m", markers, "-n", "0", "--timeout=120", "--tb=short", "-v", "-rs", *targets], plugins=[LocalTests(targets)]
    )
    if status == pytest.ExitCode.NO_TESTS_COLLECTED:
        print("No local slow cases in the changed files.")
        return 0
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
