from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.check_result_row_counts_validated import main

pytestmark = [pytest.mark.unit, pytest.mark.fast]

UNCHECKED = "reference data differs: the run's data stamp is not the reference's data stamp. Actual rows returned: 4"


def _row(status: str, warning: str | None = None) -> dict:
    validation = {"status": status, "expected": 4 if status != "SKIPPED" else None, "actual": 4}
    if warning:
        validation["warning"] = warning
    return {"id": "1", "row_count_validation": validation}


def _write(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "tpch_sf001_duckdb_sql_20261202_000000_aaaaaaaa.json"
    path.write_text(json.dumps({"queries": rows}), encoding="utf-8")
    return path


def test_validated_row_counts_pass_with_parameter_sensitive_skips(tmp_path: Path) -> None:
    rows = [_row("PASSED"), _row("SKIPPED", "parameter sensitive: query '2' row count at scale factor 0.01")]
    assert main([str(_write(tmp_path, rows))]) == 0


def test_rows_not_checked_against_the_reference_fail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [_row("PASSED"), _row("SKIPPED", UNCHECKED)]
    assert main([str(_write(tmp_path, rows))]) == 1
    assert "1 rows were not checked against the reference: reference data differs" in capsys.readouterr().err


def test_a_run_with_no_passed_row_count_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(_write(tmp_path, [_row("SKIPPED", UNCHECKED)] * 3))]) == 1
    assert "row counts were not checked against the reference" in capsys.readouterr().err


def test_a_failed_row_count_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(_write(tmp_path, [_row("PASSED"), _row("FAILED")]))]) == 1
    assert "1 row counts FAILED" in capsys.readouterr().err


def test_a_result_without_row_count_validation_fails(tmp_path: Path) -> None:
    assert main([str(_write(tmp_path, [{"id": "1"}]))]) == 1


def test_a_measurement_row_without_evidence_fails_beside_a_passed_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row("PASSED"), {"id": "2", "run_type": "measurement"}]
    assert main([str(_write(tmp_path, rows))]) == 1
    assert "measurement rows without evidence: 1" in capsys.readouterr().err


def test_a_warmup_row_without_evidence_is_not_required(tmp_path: Path) -> None:
    rows = [_row("PASSED"), {"id": "1", "run_type": "warmup"}]
    assert main([str(_write(tmp_path, rows))]) == 0
