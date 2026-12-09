from __future__ import annotations

import json
from datetime import datetime

import pytest

from benchbox.core.results import plans_companion
from benchbox.core.results.loader import _reconstruct_query_results
from benchbox.core.results.plans_companion import RAW_EXPLAIN_OMITTED_KEY, plans_companion_text, slim_plans_payload
from benchbox.core.results.query_plan_models import (
    FingerprintIntegrity,
    LogicalOperator,
    LogicalOperatorType,
    PhysicalOperator,
    QueryPlanDAG,
)
from benchbox.core.results.schema import build_plans_payload
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

RAW_JSON = json.dumps({"name": "EXPLAIN", "children": [{"name": "SCAN", "extra_info": {"Table": "t"}}]}, indent=4)


def _plan(raw: str | None = RAW_JSON) -> QueryPlanDAG:
    leaf = LogicalOperator(
        operator_type=LogicalOperatorType.SCAN,
        operator_id="scan",
        table_name="t",
        physical_operator=PhysicalOperator(
            operator_type="SEQ_SCAN",
            operator_id="p1",
            properties={"rows": 0, "note": None},
            platform_metadata={"cardinality": 5, "path": "/tmp/x"},
        ),
    )
    root = LogicalOperator(
        operator_type=LogicalOperatorType.FILTER,
        operator_id="filter",
        children=[leaf],
        filter_expressions=["a > 1"],
        join_conditions=[],
    )
    return QueryPlanDAG(query_id="Q1", platform="duckdb", logical_root=root, raw_explain_output=raw)


def _results(rows: list[dict]):
    return make_benchmark_results(
        benchmark_id="tpcds",
        benchmark_name="tpcds",
        platform="duckdb",
        execution_id="slim",
        timestamp=datetime(2026, 1, 1),
        duration_seconds=1.0,
        total_queries=len(rows),
        successful_queries=len(rows),
        query_plans_captured=1,
        query_results=rows,
    )


def _row(plan: QueryPlanDAG, stream: int, test_type: str, query_id: str = "Q1", iteration: int = 1) -> dict:
    return {
        "query_id": query_id,
        "stream_id": stream,
        "test_type": test_type,
        "iteration": iteration,
        "run_type": "measurement",
        "status": "SUCCESS",
        "query_plan": plan,
        "plan_fingerprint": plan.plan_fingerprint,
        "plan_capture_time_ms": 1.25,
    }


@pytest.mark.parametrize("benchmark_rows", ["tpcds", "tpch"])
def test_companion_keys_name_stream_and_test_type_for_both_benchmarks(benchmark_rows: str) -> None:
    plan = _plan()
    if benchmark_rows == "tpcds":
        rows = [
            _row(plan, 0, "power", iteration=0),
            _row(plan, 1, "power", iteration=1),
            _row(plan, 2, "throughput"),
        ]
        expected = ["Q1#0:power", "Q1#1:power", "Q1#2:throughput"]
    else:
        rows = [_row(plan, 0, "power", iteration=1), _row(plan, 0, "power", iteration=2)]
        expected = ["Q1#0:power"]

    keys = list(build_plans_payload(_results(rows))["queries"])

    assert keys == expected
    assert "Q1#0" not in keys


def test_slimming_drops_empty_fields_and_physical_metadata_only() -> None:
    payload = build_plans_payload(_results([_row(_plan(), 0, "power")]))
    entry = payload["queries"]["Q1#0:power"]
    assert entry["plan"]["logical_root"]["children"][0]["physical_operator"]["platform_metadata"]

    local = slim_plans_payload(payload)["queries"]["Q1#0:power"]["plan"]["logical_root"]["children"][0]
    assert local["physical_operator"]["platform_metadata"] == {"cardinality": 5, "path": "/tmp/x"}

    slim_entry = slim_plans_payload(payload, drop_platform_metadata=True)["queries"]["Q1#0:power"]
    root = slim_entry["plan"]["logical_root"]
    physical = root["children"][0]["physical_operator"]

    assert "platform_metadata" not in physical
    assert physical["properties"] == {"rows": 0}
    assert "join_conditions" not in root
    assert root["filter_expressions"] == ["a > 1"]
    assert "estimated_cost" not in slim_entry["plan"]
    assert slim_entry["iteration"] == 1
    assert entry["plan"]["logical_root"]["children"][0]["physical_operator"]["platform_metadata"]


def test_companion_text_is_compact_and_raw_explain_json_is_minified() -> None:
    payload = build_plans_payload(_results([_row(_plan(), 0, "power")]))
    text = plans_companion_text(payload)

    assert "\n  " not in text and text.endswith("}\n") and text.count("\n") == 1
    raw = json.loads(text)["queries"]["Q1#0:power"]["plan"]["raw_explain_output"]
    assert raw == json.dumps(json.loads(RAW_JSON), separators=(",", ":"))


def test_non_json_raw_explain_is_left_alone() -> None:
    raw = "Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)\n  Filter: (a > 1)"
    payload = build_plans_payload(_results([_row(_plan(raw), 0, "power")]))

    plan = json.loads(plans_companion_text(payload))["queries"]["Q1#0:power"]["plan"]

    assert plan["raw_explain_output"] == raw


def test_slimming_leaves_fingerprints_unchanged_and_plans_loadable() -> None:
    plan = _plan()
    payload = build_plans_payload(_results([_row(plan, 0, "power")]))
    written = json.loads(plans_companion_text(payload))
    entry = written["queries"]["Q1#0:power"]

    assert entry["fingerprint"] == plan.plan_fingerprint
    assert entry["plan"]["plan_fingerprint"] == plan.plan_fingerprint
    reloaded = QueryPlanDAG.from_dict(entry["plan"])
    assert reloaded.plan_fingerprint == plan.plan_fingerprint
    assert reloaded.fingerprint_integrity == FingerprintIntegrity.VERIFIED
    assert reloaded.compute_plan_fingerprint() == plan.plan_fingerprint

    compact = [
        {"id": "1", "iter": 1, "stream": 0, "run_type": "measurement", "status": "SUCCESS", "test_type": "power"}
    ]
    rows = _reconstruct_query_results(compact, [], written)
    assert rows[0]["query_plan"].plan_fingerprint == plan.plan_fingerprint
    assert rows[0]["query_plan"].logical_root.children[0].table_name == "t"


def test_under_cap_companion_has_no_omission_marker() -> None:
    payload = build_plans_payload(_results([_row(_plan(), 0, "power")]))
    written = json.loads(plans_companion_text(payload))

    assert RAW_EXPLAIN_OMITTED_KEY not in written
    assert "raw_explain_output" in written["queries"]["Q1#0:power"]["plan"]


def test_over_cap_companion_drops_raw_explain_everywhere_and_sets_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan()
    rows = [_row(plan, 0, "power", query_id=str(index)) for index in range(1, 4)]
    payload = build_plans_payload(_results(rows))
    full = plans_companion_text(payload)
    without_raw = len(full.encode()) - 3 * len(json.dumps(json.loads(RAW_JSON), separators=(",", ":")).encode())
    monkeypatch.setattr(plans_companion, "PLANS_COMPANION_BYTE_CAP", without_raw + 200)

    capped = json.loads(plans_companion_text(payload))
    assert capped[RAW_EXPLAIN_OMITTED_KEY] is True
    assert all("raw_explain_output" not in entry["plan"] for entry in capped["queries"].values())
    assert all(entry["plan"]["logical_root"] for entry in capped["queries"].values())
    assert all(entry["fingerprint"] == plan.plan_fingerprint for entry in capped["queries"].values())

    monkeypatch.setattr(plans_companion, "PLANS_COMPANION_BYTE_CAP", len(full.encode()))
    assert RAW_EXPLAIN_OMITTED_KEY not in json.loads(plans_companion_text(payload))


def test_published_companion_bytes_are_compact_and_keep_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.core.results.canonical_json import canonical_companion_bytes, canonical_json_bytes

    payload = build_plans_payload(_results([_row(_plan(), 0, "power", query_id=str(i)) for i in range(1, 4)]))
    local = plans_companion_text(payload).encode()
    published = canonical_companion_bytes("run.plans.json", json.loads(local))

    assert len(published) < len(canonical_json_bytes(json.loads(local)))
    assert published.count(b"\n") == 1
    assert "platform_metadata" not in published.decode()

    monkeypatch.setattr(plans_companion, "PLANS_COMPANION_BYTE_CAP", len(published) - 1)
    capped = canonical_companion_bytes("run.plans.json", json.loads(local))
    assert len(capped) < len(published)
    assert json.loads(capped)[RAW_EXPLAIN_OMITTED_KEY] is True
    assert canonical_companion_bytes("run.tuning.json", {"a": 1}) == canonical_json_bytes({"a": 1})
