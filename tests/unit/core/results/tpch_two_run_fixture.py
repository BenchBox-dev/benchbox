from __future__ import annotations

import copy

from tests.unit.scripts.explorer_pipeline.conftest import combined_bundle

STREAMS = 2
SET_SHIFT = STREAMS + 1


def _shift_refresh(block: dict, key: str) -> None:
    if key in block:
        block[key] += SET_SHIFT
    for function in block.get("refresh_functions") or []:
        function["update_set"] += SET_SHIFT


def two_run_bundle(first: tuple[float, float] = (300.0, 1000.0), second: tuple[float, float] = (400.0, 2000.0)) -> dict:
    data = combined_bundle(benchmark="tpch", qph=first[0], power=first[1])
    data["version"] = data["result_schema_version"] = "2.9"
    other = combined_bundle(benchmark="tpch", qph=second[0], power=second[1])
    for query in copy.deepcopy(other["queries"]):
        query["run"] = 2
        if query["test_type"] == "throughput":
            query["stream"] += STREAMS
        data["queries"].append(query)
    power_2 = copy.deepcopy(other["phases"]["power_test"])
    _shift_refresh(power_2, "refresh_first_set")
    throughput_2 = copy.deepcopy(other["phases"]["throughput_test"])
    for stream in throughput_2["stream_results"]:
        stream["stream_id"] += STREAMS
    throughput_2["stream_numbering"] = {"first_stream_id": STREAMS + 1}
    refresh_stream = throughput_2["refresh_stream"]
    refresh_stream["first_set"] += SET_SHIFT
    for pair in refresh_stream["pairs"]:
        pair["update_set"] += SET_SHIFT
        for function in pair["functions"]:
            function["update_set"] += SET_SHIFT
    data["phases"]["power_test_2"] = power_2
    data["phases"]["throughput_test_2"] = throughput_2
    data["summary"]["queries"]["total"] = len(data["queries"])
    data["summary"]["queries"]["passed"] = len(data["queries"])
    return data
