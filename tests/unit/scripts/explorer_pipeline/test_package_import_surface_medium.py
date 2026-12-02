from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[4]

EXPECTED_EXPORTS = {
    "BuildStats": "pipeline",
    "BundleTransformer": "transformer",
    "DetailResult": "models",
    "DuckDBSnapshotBuilder": "duckdb_builder",
    "ExplorerPipeline": "pipeline",
    "ManifestEntry": "models",
    "QueryTiming": "models",
}


def test_from_import_of_public_name_works_in_fresh_interpreter() -> None:
    script = (
        "import importlib, sys\n"
        "module = importlib.import_module('_project.scripts.explorer_pipeline')\n"
        "for name in sys.argv[1:]:\n"
        "    getattr(module, name)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, *sorted(EXPECTED_EXPORTS)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
