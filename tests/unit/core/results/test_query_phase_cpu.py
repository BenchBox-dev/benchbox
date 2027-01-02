from __future__ import annotations

import json
from typing import Any

import pytest

from benchbox.core.results.environment import build_query_phase_cpu_block
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.schema import SchemaV2Validator, build_result_payload
from tests.unit.core.results.test_host_load_environment import _result

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _use(**changes: Any) -> dict[str, Any]:
    return {
        "duration_seconds": 10.0,
        "machine_cpu_seconds": 65.0,
        "benchbox_cpu_seconds": 40.0,
        "engine_in_process_tree": True,
        **changes,
    }


@pytest.mark.parametrize("runtime_type", ["local_process", "dataframe_process"])
def test_other_programs_use_is_what_benchbox_did_not_use(runtime_type: str):
    block = build_query_phase_cpu_block(_use(), runtime_type)

    assert block["other_programs_cores"] == 2.5
    assert block["unknown_reason"] is None


@pytest.mark.parametrize(
    ("use", "runtime_type", "reason"),
    [
        (_use(), "docker_container", "engine_outside_benchbox"),
        (_use(), "remote_server", "engine_outside_benchbox"),
        (_use(), "serverless", "engine_outside_benchbox"),
        (_use(), "unknown", "engine_outside_benchbox"),
        (_use(), None, "engine_outside_benchbox"),
        (_use(engine_in_process_tree=False), "local_process", "engine_outside_benchbox"),
        (_use(duration_seconds=0.9), "local_process", "query_phase_too_short"),
    ],
)
def test_a_figure_that_cannot_be_known_gives_the_reason(use: dict[str, Any], runtime_type: str | None, reason: str):
    block = build_query_phase_cpu_block(use, runtime_type)

    assert block["other_programs_cores"] is None
    assert block["unknown_reason"] == reason
    assert block["machine_cpu_seconds"] == 65.0


def test_rounding_in_the_counters_never_gives_a_negative_figure():
    assert build_query_phase_cpu_block(_use(benchbox_cpu_seconds=65.1), "local_process")["other_programs_cores"] == 0.0


def test_the_block_is_valid_and_survives_loading_and_exporting_again(tmp_path):
    result = _result({"query_phase_cpu": _use()})
    result.execution_environment = {"platform_runtime": {"runtime_type": "local_process"}}
    first = build_result_payload(result)
    SchemaV2Validator().validate(first)
    path = tmp_path / "result.json"
    path.write_text(json.dumps(first, default=str), encoding="utf-8")

    loaded, _ = load_result_file(path)
    second = build_result_payload(loaded)

    assert first["environment"]["query_phase_cpu"]["other_programs_cores"] == 2.5
    assert second["environment"]["query_phase_cpu"] == first["environment"]["query_phase_cpu"]


def test_a_result_without_the_measurement_has_no_block():
    assert "query_phase_cpu" not in build_result_payload(_result(None))["environment"]
