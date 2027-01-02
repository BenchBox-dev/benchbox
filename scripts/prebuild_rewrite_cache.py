from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from _pytest.assertion import AssertionState
from _pytest.assertion.rewrite import PYC_TAIL, _rewrite_test, _write_pyc, get_cache_dir
from _pytest.config import Config, get_config

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_PATTERNS = ("test_*.py", "*_test.py", "conftest.py")


def discover_test_files(root: Path) -> list[Path]:
    return sorted({path for pattern in TEST_PATTERNS for path in root.rglob(pattern)})


def _bare_config() -> Config:
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    os.environ.pop("PYTEST_ADDOPTS", None)
    os.environ.pop("PYTEST_PLUGINS", None)
    args = ["--noconftest", "-c", os.devnull, "-p", "no:cacheprovider"]
    config = get_config(args)
    config.parse(args)
    return config


def prebuild(paths: Sequence[Path]) -> int:
    config = _bare_config()
    state = AssertionState(config, "rewrite")
    written = 0
    for path in paths:
        source_stat, code = _rewrite_test(path, config)
        target = get_cache_dir(path) / (path.stem + PYC_TAIL)
        target.parent.mkdir(exist_ok=True)
        written += _write_pyc(state, code, source_stat, target)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write pytest's assertion-rewrite cache without collecting tests.")
    parser.add_argument("root", nargs="?", type=Path, default=REPO_ROOT / "tests")
    args = parser.parse_args(argv)
    paths = discover_test_files(args.root.resolve())
    workers = max(1, min(os.cpu_count() or 1, len(paths)))
    chunks = [paths[index::workers] for index in range(workers)]
    with ProcessPoolExecutor(workers) as pool:
        written = sum(pool.map(prebuild, chunks))
    print(f"{written} of {len(paths)} test files cached")
    return 0 if written == len(paths) else 1


if __name__ == "__main__":
    sys.exit(main())
