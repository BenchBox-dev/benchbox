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


def test_check_accepts_a_release_with_every_scale(capsys: pytest.CaptureFixture[str]) -> None:
    from _project.scripts.record_datagen_scale_evidence import main

    assert main(["--release", "0.4.11", "--check"]) == 0
    assert capsys.readouterr().err == ""


def test_check_names_every_benchmark_of_a_release_without_evidence(capsys: pytest.CaptureFixture[str]) -> None:
    from _project.scripts.record_datagen_scale_evidence import main

    assert main(["--release", "0.4.8", "--check"]) == 1
    reported = capsys.readouterr().err
    assert all(name in reported for name in ("tpcds (SF 10)", "tpcds_obt (SF 1)", "tpch (SF 1)", "vector_search (all"))


def test_check_names_a_scale_missing_from_partial_evidence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from _project.scripts.record_datagen_scale_evidence import main
    from benchbox.utils import datagen_scale_evidence

    partial = {**datagen_scale_evidence.RELEASE_SCALE_EVIDENCE, ("tpch", "0.4.11"): frozenset({1.0})}
    monkeypatch.setattr(datagen_scale_evidence, "RELEASE_SCALE_EVIDENCE", partial)

    assert main(["--release", "0.4.11", "--check"]) == 1
    assert capsys.readouterr().err.strip().endswith("for: tpch (SF 10)")
