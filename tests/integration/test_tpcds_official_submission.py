from __future__ import annotations

import json
from pathlib import Path
from typing import Any, TypedDict

import pytest

from benchbox.core.results.query_status import QUALIFICATION_PASSED_STATUS, row_count_skip_is_documented
from tests.integration._cli_e2e_utils import run_cli_command

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
]


class OfficialRun(TypedDict):
    statements: int
    phases: str
    streams: str
    extra: list[str]


OFFICIAL_RUNS: dict[str, OfficialRun] = {
    "tpcds": {
        "statements": 103,
        "phases": "load,power,throughput,maintenance",
        "streams": "4",
        "extra": [],
    },
    "tpch": {
        "statements": 22,
        "phases": "load,power,throughput",
        "streams": "2",
        "extra": ["--benchmark-option", "tpch_refresh_functions=true"],
    },
}


def _measured_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for row in payload["queries"]
        if row.get("run_type") == "measurement" and isinstance(row.get("row_count_validation"), dict)
    ]


def _assert_official_evidence(payload: dict[str, Any], statements: int) -> None:
    assert payload["benchmark"]["compliance_class"] == "official"
    assert payload["benchmark"]["scale_factor"] == 1.0
    assert payload["summary"]["validation"] == "passed"
    assert payload["execution"]["seed_source"] == "load_end_time"
    assert isinstance(payload["execution"]["seed"], int)

    receipt = payload["validation"]["qualification"]
    assert receipt["status"] == QUALIFICATION_PASSED_STATUS
    assert len(receipt["expected_statements"]) == statements
    assert [entry["statement"] for entry in receipt["statements"]] == receipt["expected_statements"]
    assert receipt["run"]["id"] == payload["run"]["id"]

    rows = _measured_rows(payload)
    statuses = [row["row_count_validation"]["status"] for row in rows]
    assert "FAILED" not in statuses
    assert all(
        row_count_skip_is_documented(row["row_count_validation"], maintenance=row.get("test_type") == "maintenance")
        for row in rows
        if row["row_count_validation"]["status"] == "SKIPPED"
    )
    passed_tests = {row.get("test_type") for row in rows if row["row_count_validation"]["status"] == "PASSED"}
    assert "power" in passed_tests, "no PASSED measurement row in the power test"
    assert "throughput" in passed_tests, "no PASSED measurement row in the throughput test"


@pytest.mark.parametrize("benchmark_id", sorted(OFFICIAL_RUNS))
def test_official_run_produces_a_submittable_bundle(benchmark_id: str, tmp_path: Path) -> None:
    plan = OFFICIAL_RUNS[benchmark_id]
    output_root = tmp_path / "benchmark-runs"
    env = {
        "BENCHBOX_OUTPUT_DIR": str(output_root),
        "BENCHBOX_MACHINE_ID_SALT": "integration-test-salt",
    }

    run = run_cli_command(
        [
            "run",
            "--official",
            "--platform",
            "duckdb",
            "--benchmark",
            benchmark_id,
            "--scale",
            "1",
            "--phases",
            plan["phases"],
            "--streams",
            plan["streams"],
            "--iterations",
            "1",
            *plan["extra"],
            "--no-progress",
            "--non-interactive",
        ],
        env=env,
        timeout=1800.0,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    result_files = sorted((output_root / "results").glob("*.json"))
    assert len(result_files) == 1, f"Expected one result bundle, found {result_files}"

    payload = json.loads(result_files[0].read_text(encoding="utf-8"))
    _assert_official_evidence(payload, plan["statements"])
    if benchmark_id == "tpch":
        run_two = [row for row in payload["queries"] if row.get("run") == 2]
        assert {"power_test_2", "throughput_test_2"} <= set(payload["phases"])
        assert payload["summary"]["tpc_metrics"]["reported_run"] in (1, 2)
        assert {row.get("test_type") for row in run_two} >= {"power", "throughput"}
        assert sorted({row["stream"] for row in run_two if row.get("test_type") == "throughput"}) == [3, 4]

    submit = run_cli_command(
        [
            "submit",
            str(result_files[0]),
            "--output",
            str(tmp_path / "submission"),
            "--dry-run",
        ],
        env=env,
    )

    assert submit.returncode == 0, submit.stdout + submit.stderr
    assert "Dry-run preview" in submit.stdout
    assert "Submission refused" not in submit.stdout
