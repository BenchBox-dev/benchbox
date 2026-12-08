from __future__ import annotations

import json
from typing import Any

import pytest

from benchbox.core.query_plans.visualization import VisualizationOptions, render_plan
from benchbox.core.results.query_plan_models import FingerprintIntegrity, QueryPlanDAG
from scripts import verify_seed_intake as verifier

from .test_verify_seed_intake import FIXTURE

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture
def published_plans() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    return primary, plans, plans["queries"]["Q1#0:power"]


def _leaf(entry: dict[str, Any]) -> dict[str, Any]:
    node = entry["plan"]["logical_root"]
    while node["children"]:
        node = node["children"][0]
    return node


def test_published_plan_wire_renders(published_plans: tuple[dict, dict, dict]) -> None:
    primary, plans, entry = published_plans
    _leaf(entry)["properties"]["fixture_detail"] = {"values": [1, True, None]}
    verifier.check_plans(primary, plans)
    rendered = render_plan(QueryPlanDAG.from_dict(entry["plan"]), VisualizationOptions(show_physical=True))
    assert "Query Plan: 1\n" in rendered
    assert "Sort Keys:" in rendered
    assert "Physical:" in rendered


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("filter_expressions", [17]),
        ("filter_expressions", "not a sequence of expressions"),
        ("join_conditions", [False]),
        ("aggregation_functions", [3]),
        ("group_by_keys", [None]),
        ("projection_expressions", [5]),
        ("table_name", 1),
        ("join_type", 1),
        ("limit_count", True),
        ("offset_count", 1.5),
        ("sort_keys", [{"expr": ["key"], "direction": "ASC"}]),
        ("sort_keys", [{"expr": "key", "direction": True}]),
        ("sort_keys", [{"expr": "key"}]),
        ("operator_id", 42),
        ("properties", []),
    ],
)
def test_matching_fingerprint_does_not_certify_deep_wire_fields(
    published_plans: tuple[dict, dict, dict], field: str, value: Any
) -> None:
    primary, plans, entry = published_plans
    _leaf(entry)[field] = value
    plan = entry["plan"]
    fingerprint = QueryPlanDAG.from_dict(plan, verify_fingerprint=False).compute_plan_fingerprint()
    plan["plan_fingerprint"] = entry["fingerprint"] = fingerprint
    entry.pop("fingerprint_normalized", None)
    assert QueryPlanDAG.from_dict(plan).fingerprint_integrity == FingerprintIntegrity.VERIFIED
    with pytest.raises(verifier.Refusal, match=field):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize(
    ("scope", "field", "value", "reason"),
    [
        ("dag", "query_id", 1, "no matching logical plan"),
        ("dag", "platform", ["duckdb"], "no matching logical plan"),
        ("dag", "fingerprint_version", True, "fingerprint version"),
        ("dag", "plan_fingerprint", None, "fingerprint"),
        ("node", "children", [False], "logical operator object"),
        ("node", "physical_operator", [], "physical operator object"),
        ("node", "truncated_at_depth", "2", "truncated logical operator"),
        ("physical", "operator_id", 3, "physical operator operator_id"),
        ("physical", "operator_type", [], "physical operator operator_type"),
        ("physical", "properties", None, "physical operator properties"),
        ("physical", "platform_metadata", [], "physical operator platform_metadata"),
    ],
)
def test_rejects_invalid_wire_objects_before_loading(
    published_plans: tuple[dict, dict, dict], scope: str, field: str, value: Any, reason: str
) -> None:
    primary, plans, entry = published_plans
    node = _leaf(entry)
    {"dag": entry["plan"], "node": node, "physical": node["physical_operator"]}[scope][field] = value
    with pytest.raises(verifier.Refusal, match=reason):
        verifier.check_plans(primary, plans)
