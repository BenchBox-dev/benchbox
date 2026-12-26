from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SCRIPT = Path(__file__).resolve().parents[3] / "_project" / "scripts" / "record_datagen_scale_evidence.py"


def test_script_runs_by_path_outside_the_repository(tmp_path: Path) -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout


@pytest.mark.parametrize(
    ("release", "missing"), [("0.4.11", []), ("0.4.8", ["tpcds", "tpcds_obt", "tpch", "vector_search"])]
)
def test_check_names_the_benchmarks_a_release_has_no_evidence_for(
    release: str, missing: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from _project.scripts.record_datagen_scale_evidence import main

    assert main(["--release", release, "--check"]) == int(bool(missing))
    reported = capsys.readouterr().err
    assert all(name in reported for name in missing)
