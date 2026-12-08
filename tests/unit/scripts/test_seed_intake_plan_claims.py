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
