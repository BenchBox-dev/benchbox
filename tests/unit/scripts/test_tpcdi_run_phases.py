from __future__ import annotations

from pathlib import Path

import pytest

from scripts.tpcdi import run_phases

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        ("FAILED", 1),
        ("ERROR", 1),
        ("PARTIAL", 1),
        ("TIMED_OUT", 1),
        ("interrupted", 1),
        ("NOT_VALIDATED", 1),
        ("PASSED", 0),
    ],
)
def test_reports_audit_outcome_and_exits_successfully_only_for_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str, exit_code: int
) -> None:
    passed = status == "PASSED"
    summary = {
        "validation_status": status,
        "tpcdi": {
            "audit": {"failed": [] if passed else ["DimTrade row count"]},
            "validity": {"valid": passed, "reasons": []},
            "visibility": {"gaps": []},
        },
        "tpcdi_metrics": {"tpc_di_rps": 3017} if passed else None,
        "query_results": [{"query_id": "TDI_HISTORICAL", "execution_time_seconds": 12.5}],
    }
    monkeypatch.setattr(run_phases, "run", lambda args: summary)
    argv = [
        "--scale-factor",
        "3",
        "--staging",
        str(tmp_path / "staging"),
        "--database",
        str(tmp_path / "tpcdi.duckdb"),
        "--output",
        str(tmp_path / "result.json"),
    ]

    assert run_phases.main(argv) == exit_code
    output = capsys.readouterr().out
    assert "timed row TDI_HISTORICAL: 12.500 s" in output
    if passed:
        assert "TPC_DI_RPS 3017" in output
    else:
        assert "DimTrade row count" in output
        assert "TPC_DI_RPS" not in output
