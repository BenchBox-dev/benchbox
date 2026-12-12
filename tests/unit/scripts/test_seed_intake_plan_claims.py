from __future__ import annotations

import json
from typing import Any

import pytest

from benchbox.core.query_plans.visualization import VisualizationOptions, render_plan
from benchbox.core.results.query_plan_models import QueryPlanDAG
from scripts import verify_seed_intake as verifier

from .test_verify_seed_intake import FIXTURE

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("reverse_rows", [False, True])
@pytest.mark.parametrize("reverse_diagnostics", [False, True])
@pytest.mark.parametrize(
    ("iterations", "refusal"),
    [
        ((1, 2), None),
        ((1,), "no corresponding companion diagnostic"),
        ((None,), "ambiguous companion diagnostics"),
        ((None, 1), "ambiguous companion diagnostics"),
        ((None, None), "ambiguous companion diagnostics"),
        ((1, 1, 2), "ambiguous companion diagnostics"),
    ],
)
def test_repeated_capture_failures_require_distinct_diagnostics(
    reverse_rows: bool, reverse_diagnostics: bool, iterations: tuple[int | None, ...], refusal: str | None
) -> None:
    row = {"id": "Q1", "ms": 1, "status": "SUCCESS", "run_type": "measurement", "stream": 0}
    rows = [
        dict(row, iter=1, plan_capture_error="timed out"),
        dict(row, iter=2, plan_capture_error="timed out"),
        dict(row, id="Q2", iter=1),
        dict(row, id="Q2", iter=2),
    ]
    errors = [{"query_id": "Q2", "error": "timed out"}]
    for iteration in iterations:
        error: dict[str, Any] = {"query_id": "Q1", "error": "timed out"}
        if iteration is not None:
            error["iteration"] = iteration
        errors.append(error)
    if reverse_rows:
        rows.reverse()
    if reverse_diagnostics:
        errors.reverse()
    payload = {"queries": {}, "errors": errors}
    if refusal is None:
        verifier.check_plan_attachments(rows, payload)
    else:
        with pytest.raises(verifier.Refusal, match=refusal):
            verifier.check_plan_attachments(rows, payload)


def test_query_summary_cannot_corroborate_one_of_several_uncaptured_executions() -> None:
    row = {"id": "Q1", "ms": 1, "status": "SUCCESS", "run_type": "measurement", "stream": 0}
    rows = [dict(row, iter=1, plan_capture_error="timed out"), dict(row, iter=2)]
    payload = {"queries": {}, "errors": [{"query_id": "Q1", "error": "timed out"}]}
    with pytest.raises(verifier.Refusal, match="ambiguous companion diagnostics"):
        verifier.check_plan_attachments(rows, payload)


@pytest.mark.parametrize(
    ("selector", "first", "second", "suffix"),
    [("stream", 0, 1, "0"), ("test_type", "power", "throughput", "0:power"), ("run", 1, 2, "0")],
)
@pytest.mark.parametrize("reverse_rows", [False, True])
def test_capture_and_diagnostics_cover_groups_not_queries_or_iterations(
    selector: str, first: int | str, second: int | str, suffix: str, reverse_rows: bool
) -> None:
    row = {"id": "Q1", "ms": 1, "stream": 0, "status": "SUCCESS"}
    captured = {**row, selector: first, "iter": 2}
    uncovered = {**row, selector: second, "iter": 1}
    rows = [
        dict(captured, iter=1),
        captured,
        uncovered,
        dict(uncovered, iter=0, run_type="warmup"),
        dict(uncovered, iter=3, status="SKIPPED"),
    ]
    if reverse_rows:
        rows.reverse()
    queries = {f"1#{suffix}": {"plan": {"plan_text": "Sequential scan"}, "iteration": 2}}
    error = {"query_id": 1, "error": "timed out"}
    payload = {"queries": queries, "errors": []}
    with pytest.raises(verifier.Refusal, match="1 run/stream/test-type groups"):
        verifier.check_plan_attachments(rows, payload)
    payload["errors"] = [error]
    with pytest.raises(verifier.Refusal, match="1 run/stream/test-type groups"):
        verifier.check_plan_attachments(rows, payload)
    if selector == "run":
        with pytest.raises(verifier.Refusal, match="ambiguous companion diagnostics"):
            verifier.check_plan_attachments(rows, {**payload, "errors": [dict(error, iteration=1)]})
        rows.remove(dict(captured, iter=1))
        payload["errors"] = [dict(error, iteration=1)]
    else:
        payload["errors"] = [dict(error, **{"stream_id" if selector == "stream" else selector: second})]
    verifier.check_plan_attachments(rows, payload)


@pytest.mark.parametrize("reverse_rows", [False, True])
@pytest.mark.parametrize("reverse_diagnostics", [False, True])
@pytest.mark.parametrize("record_failure", [False, True])
def test_execution_diagnostics_must_match_distinct_uncaptured_rows(
    reverse_rows: bool, reverse_diagnostics: bool, record_failure: bool
) -> None:
    first: dict[str, Any] = {"id": "Q1", "ms": 1, "stream": 0, "iter": 1}
    if record_failure:
        first["plan_capture_error"] = "timed out"
    rows = [first, dict(first, iter=2)]
    if reverse_rows:
        rows.reverse()
    summary = {"query_id": "1", "error": "timed out"}
    claims = [dict(summary, iteration=1), dict(summary, iteration=2)]
    if reverse_diagnostics:
        claims.reverse()
    verifier.check_plan_attachments(rows, {"queries": {}, "errors": claims})
    for claim in (dict(summary, stream_id=0), dict(summary, stream_id=0, iteration=1)):
        errors = [*claims, claim] if reverse_diagnostics else [claim, *claims]
        with pytest.raises(verifier.Refusal, match="ambiguous companion diagnostics"):
            verifier.check_plan_attachments(rows, {"queries": {}, "errors": errors})


def test_query_summary_covers_one_eligible_group_without_claiming_an_iteration() -> None:
    row = {"id": "Q1", "ms": 1, "stream": 0}
    rows = [dict(row, iter=1), dict(row, iter=2), dict(row, stream=1, iter=0, run_type="warmup")]
    diagnostics = [{"query_id": 1, "error": "timed out"}]
    verifier.check_plan_attachments(rows, {"queries": {}, "errors": diagnostics})
    diagnostics[0]["stream_id"] = 1
    with pytest.raises(verifier.Refusal, match="do not identify an uncaptured"):
        verifier.check_plan_attachments(rows, {"queries": {}, "errors": diagnostics})


def test_summary_does_not_extend_a_qualified_diagnostic_to_another_stream() -> None:
    row = {"id": "Q1", "ms": 1, "iter": 1}
    rows = [dict(row, stream=0), dict(row, stream=1)]
    summary = {"query_id": 1, "error": "timed out"}
    diagnostics = [summary, dict(summary, stream_id=0)]
    with pytest.raises(verifier.Refusal, match="1 run/stream/test-type groups"):
        verifier.check_plan_attachments(rows, {"queries": {}, "errors": diagnostics})
    diagnostics.append(dict(summary, stream_id=1))
    verifier.check_plan_attachments(rows, {"queries": {}, "errors": diagnostics})


def _deep_scan_properties(plan: dict[str, Any]) -> dict[str, Any]:
    operator = plan["logical_root"]
    while operator["children"]:
        operator = operator["children"][0]
    return operator["physical_operator"]["properties"]


def test_published_plan_with_physical_estimates_renders() -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plan = plans["queries"]["Q1#0:power"]["plan"]
    options = VisualizationOptions(show_physical=True)
    verifier.check_plans(primary, plans)
    assert "Physical:" in render_plan(QueryPlanDAG.from_dict(plan), options)

    _deep_scan_properties(plan).update(estimated_rows=1234, estimated_cost=1.25)
    verifier.check_plans(primary, plans)
    rendered = render_plan(QueryPlanDAG.from_dict(plan), options)
    assert "Rows: 1,234" in rendered
    assert "Cost: 1.25" in rendered


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("estimated_rows", "1234", "estimated row count"),
        ("estimated_rows", True, "estimated row count"),
        ("estimated_rows", 1.5, "estimated row count"),
        ("estimated_rows", -1, "estimated row count"),
        ("estimated_cost", "1.25", "estimated cost"),
        ("estimated_cost", False, "estimated cost"),
        ("estimated_cost", -1, "estimated cost"),
    ],
)
def test_rejects_invalid_deep_physical_estimates(field: str, value: Any, reason: str) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    _deep_scan_properties(plans["queries"]["Q1#0:power"]["plan"])[field] = value
    with pytest.raises(verifier.Refusal, match=reason):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("version", ["2.0", "2.1", "2.2", "2.3", "2.4"])
def test_legacy_scored_query_in_a_mixed_primary_needs_plan_evidence(version: str) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    primary["result_schema_version"] = primary["version"] = plans["version"] = version
    primary["queries"].append({"id": "Q99", "ms": 1, "status": "SUCCESS"})
    with pytest.raises(verifier.Refusal, match="without plan evidence"):
        verifier.check_plans(primary, plans)
    plans["errors"] = [{"query_id": "Q99", "error": "Query plan not captured"}]
    plans["capture_failures"] += 1
    verifier.check_plans(primary, plans)


@pytest.mark.parametrize("flag", [True, None, 0, "false"])
def test_truncation_declaration_cannot_certify_a_complete_plan(flag: Any) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans["truncated"] = flag
    with pytest.raises(verifier.Refusal, match="truncated or indeterminate"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("first_run", [None, 1])
def test_run_claim_must_correspond_to_an_actual_execution(first_run: int | None) -> None:
    row = {"id": "Q1", "ms": 2, "status": "SUCCESS"}
    first = dict(row, iter=1)
    if first_run is not None:
        first["run"] = first_run
    rows = [first, dict(row, run=2, iter=2)]
    error = {"query_id": "Q1", "error": "not captured"}
    claims = [dict(error, run=1, iteration=1), dict(error, run=2, iteration=2)]
    verifier.check_plan_attachments(rows, {"queries": {}, "errors": claims})
    with pytest.raises(verifier.Refusal, match="do not identify an uncaptured"):
        verifier.check_plan_attachments(rows, {"queries": {}, "errors": [claims[0], dict(error, run=1, iteration=2)]})


def test_second_run_power_rows_need_their_own_run_qualified_entries() -> None:
    row = {"id": "Q1", "ms": 1, "status": "SUCCESS", "run_type": "measurement", "stream": 0, "test_type": "power"}
    rows = [row, dict(row, run=2)]

    def entry(marker: str) -> dict[str, Any]:
        return {"plan": {"marker": marker}, "fingerprint": marker * 64}

    with pytest.raises(verifier.Refusal, match="1 run/stream/test-type groups"):
        verifier.check_plan_attachments(rows, {"queries": {"Q1#0:power": entry("a")}})
    verifier.check_plan_attachments(rows, {"queries": {"Q1#0:power": entry("a"), "Q1#0:power:2": entry("b")}})
    with pytest.raises(verifier.Refusal, match="ambiguous"):
        verifier.check_plan_attachments(rows, {"queries": {"Q1#0:power": entry("a"), "Q1#0": entry("b")}})
    with pytest.raises(verifier.Refusal, match="does not identify"):
        verifier.check_plan_attachments(rows, {"queries": {"Q1#0:power": dict(entry("b"), run=2)}})
    with pytest.raises(verifier.Refusal, match="iteration"):
        verifier.check_plan_attachments(rows, {"queries": {"Q1#0:power:2:i3": dict(entry("b"), iteration=1)}})
