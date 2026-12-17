from __future__ import annotations

import json

import pytest

from benchbox.core.read_primitives.pair_plans import compare_plan_evidence, plan_evidence

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def compare_plans(reference, challenge):
    return compare_plan_evidence(reference, challenge)[0]


def _duck_scan(filters="l_quantity>25", rows=None, **extra):
    node = {
        "operator_type": "TABLE_SCAN",
        "operator_name": "SEQ_SCAN ",
        "children": [],
        "extra_info": {"Table": "lineitem", "Filters": filters, **extra},
    }
    if rows is not None:
        node["operator_cardinality"] = 1
        node["operator_rows_scanned"] = rows
    return node


def _duck(*scans, analyzed=False):
    root = {"name": "EXPLAIN_ANALYZE" if analyzed else "EXPLAIN", "children": list(scans)}
    if analyzed:
        root["latency"] = 0.01
    return json.dumps(root)


def _pg_scan(**kw):
    return {"Node Type": "Seq Scan", "Relation Name": "lineitem", **kw}


def _pg(plan, **top):
    return json.dumps([{"Plan": plan, **top}])


def test_duckdb_scan_filter_is_residual_and_executed():
    ev = plan_evidence("duckdb", _duck(_duck_scan()), _duck(_duck_scan(rows=6000), analyzed=True))
    assert ev["residual_predicates"] == ["l_quantity>25"]
    assert ev["static_elimination"] == "retained"
    assert ev["runtime_avoidance"] == "executed"
    assert ev["work"]["rows_scanned"] == 6000


def test_duckdb_multiline_filters_split():
    ev = plan_evidence("duckdb", _duck(_duck_scan("a>1\nb<2")), None)
    assert ev["residual_predicates"] == ["a>1", "b<2"]


def test_duckdb_empty_result_is_static_elimination():
    static = _duck({"name": "EMPTY_RESULT", "children": [], "extra_info": {}})
    ev = plan_evidence("duckdb", static, None)
    assert ev["static_elimination"] == "eliminated"
    assert ev["runtime_avoidance"] == "unknown"


def test_duckdb_empty_result_beside_scan_is_partial():
    static = _duck({"name": "EMPTY_RESULT", "children": [], "extra_info": {}}, _duck_scan())
    assert plan_evidence("duckdb", static, None)["static_elimination"] == "partial"


def test_duckdb_missing_filter_does_not_imply_elimination():
    ev = plan_evidence("duckdb", _duck(_duck_scan(filters="")), None)
    assert ev["residual_predicates"] == []
    assert ev["static_elimination"] == "unknown"


def test_duckdb_filtered_scan_can_read_a_row_group_without_returning_rows():
    node = {"type": "TABLE_SCAN", "extra_info": {}, "timing": 0.001, "rows_scanned": 0, "row_groups_scanned": 1}
    evidence = plan_evidence("duckdb", None, {"operator": [node], "planner": {"total_time": 0.002}})
    assert evidence["runtime_avoidance"] == "executed"
    assert evidence["scans"][0]["row_groups_scanned"] == 1
    assert evidence["work"]["planner_ms"] == 2


def test_duckdb_zero_rows_scanned_is_avoided_and_nonzero_mix_is_partial():
    avoided = _duck(_duck_scan(rows=0), analyzed=True)
    assert plan_evidence("duckdb", None, avoided)["runtime_avoidance"] == "avoided"
    mixed = _duck(_duck_scan(rows=0), _duck_scan(rows=10), analyzed=True)
    assert plan_evidence("duckdb", None, mixed)["runtime_avoidance"] == "partial"


def test_duckdb_output_rows_alone_do_not_prove_avoidance():
    scan = _duck_scan()
    scan["operator_cardinality"] = 0
    ev = plan_evidence("duckdb", None, _duck(scan, analyzed=True))
    assert ev["runtime_avoidance"] == "unknown"
    assert ev["work"]["rows_scanned"] is None


@pytest.mark.parametrize("engine", ["duckdb", "postgres"])
@pytest.mark.parametrize("raw", [None, "", "   ", '{"name": "EXPLAIN", "children": [', "not json", 42])
def test_missing_or_truncated_evidence_is_unknown(engine, raw):
    ev = plan_evidence(engine, raw, raw)
    assert ev["static_elimination"] == "unknown"
    assert ev["runtime_avoidance"] == "unknown"
    assert ev["residuals"] == []
    assert ev["static_status"] in ("missing", "invalid")


def test_duckdb_static_plan_passed_as_analyzed_is_incomplete():
    ev = plan_evidence("duckdb", _duck(_duck_scan()), _duck(_duck_scan()))
    assert ev["analyzed_status"] == "incomplete"
    assert ev["runtime_avoidance"] == "unknown"


def test_duckdb_scan_without_scan_metric_is_unknown_even_if_others_known():
    plain = _duck_scan()
    plain["operator_cardinality"] = 5
    ev = plan_evidence("duckdb", None, _duck(plain, _duck_scan(rows=0), analyzed=True))
    assert ev["runtime_avoidance"] == "unknown"


def test_duckdb_filter_node_expression_and_non_dict_extra_info():
    node = {"name": "FILTER", "children": [], "extra_info": {"Expression": "x>1"}}
    assert plan_evidence("duckdb", _duck(node), None)["residual_predicates"] == ["x>1"]
    broken = {"name": "FILTER", "children": [], "extra_info": "x>1"}
    ev = plan_evidence("duckdb", _duck(broken), None)
    assert ev["static_status"] == "incomplete"
    assert ev["static_elimination"] == "unknown"


def test_postgres_filter_and_index_conditions_are_residuals():
    plan = _pg(
        {
            "Node Type": "Bitmap Heap Scan",
            "Relation Name": "lineitem",
            "Recheck Cond": "(l_quantity > 25)",
            "Filter": "(l_tax < 0.04)",
            "Plans": [{"Node Type": "Bitmap Index Scan", "Index Cond": "(l_quantity > 25)"}],
        }
    )
    ev = plan_evidence("postgres", plan, None)
    kinds = {(r["node"], r["kind"]) for r in ev["residuals"]}
    assert kinds == {
        ("Bitmap Heap Scan", "recheck_cond"),
        ("Bitmap Heap Scan", "filter"),
        ("Bitmap Index Scan", "index_cond"),
    }
    assert ev["residual_predicates"] == ["(l_tax < 0.04)", "(l_quantity > 25)"]
    assert ev["static_elimination"] == "retained"


@pytest.mark.parametrize("key", ["Filter", "Index Cond", "Recheck Cond"])
def test_postgres_reference_conjunct_is_retained(key):
    quantity = "(l_quantity > '25'::numeric)"
    reference = plan_evidence("postgres", _pg(_pg_scan(**{key: quantity})), None)
    predicate = f"(({quantity} AND (l_quantity > '10'::numeric)) AND (label = 'A AND B' OR x BETWEEN 1 AND 2))"
    challenge = plan_evidence("postgres", _pg(_pg_scan(**{key: predicate})), None)
    assert len(challenge["residual_predicates"]) == 3
    assert compare_plans(reference, challenge).startswith("retained: 1/1")
    assert "2 challenge-only" in compare_plans(reference, challenge)


def test_postgres_constant_false_result_is_static_elimination():
    plan = _pg({"Node Type": "Result", "One-Time Filter": "false"})
    ev = plan_evidence("postgres", plan, None)
    assert ev["static_elimination"] == "eliminated"


def test_postgres_never_executed_scan_is_avoided_but_not_static_elimination():
    plan = {
        "Node Type": "Result",
        "One-Time Filter": "false",
        "Actual Loops": 1,
        "Plans": [_pg_scan(**{"Actual Loops": 0, "Actual Rows": 0})],
    }
    ev = plan_evidence("postgres", _pg({**plan, "Plans": [_pg_scan()]}), _pg(plan, **{"Execution Time": 0.01}))
    assert ev["static_elimination"] == "retained"
    assert ev["runtime_avoidance"] == "avoided"
    assert ev["work"]["rows_scanned"] == 0
    assert ev["work"]["loops"] == 0


def test_postgres_executed_work_metrics_and_buffers():
    plan = _pg_scan(
        **{
            "Filter": "(l_quantity > 25)",
            "Actual Rows": 400,
            "Actual Loops": 2,
            "Rows Removed by Filter": 100,
            "Shared Hit Blocks": 7,
            "Shared Read Blocks": 3,
        }
    )
    analyzed = _pg(plan, **{"Planning Time": 0.5, "Execution Time": 12.0})
    ev = plan_evidence("postgres", None, analyzed)
    assert ev["runtime_avoidance"] == "executed"
    assert ev["work"] == {
        "rows_scanned": 1000,
        "row_counts_approximate": True,
        "loops": 2,
        "rows_removed": 200,
        "buffers": {"shared_hit": 7, "shared_read": 3},
        "planning_time_ms": 0.5,
        "execution_time_ms": 12.0,
    }
    assert "approximate row counts" in compare_plans(ev, ev)
    assert ev["residual_source"] == "analyzed"
    assert ev["static_elimination"] == "unknown"


def test_postgres_missing_removed_counter_leaves_rows_scanned_unknown():
    plan = _pg_scan(**{"Filter": "(x > 1)", "Actual Rows": 5, "Actual Loops": 1})
    ev = plan_evidence("postgres", None, _pg(plan))
    assert ev["runtime_avoidance"] == "executed"
    assert ev["work"]["rows_scanned"] is None
    assert ev["work"]["buffers"] is None


def test_postgres_plain_explain_as_analyzed_is_incomplete():
    ev = plan_evidence("postgres", _pg(_pg_scan()), _pg(_pg_scan()))
    assert ev["analyzed_status"] == "incomplete"
    assert ev["runtime_avoidance"] == "unknown"


def test_postgres_truncated_children_are_incomplete():
    plan = _pg({"Node Type": "Hash Join", "Plans": [_pg_scan(Filter="(x > 1)"), {"Relation Name": "orders"}]})
    ev = plan_evidence("postgres", plan, None)
    assert ev["static_status"] == "incomplete"
    assert ev["static_elimination"] == "unknown"


def test_postgres_partial_runtime_when_one_scan_never_executed():
    plan = _pg(
        {
            "Node Type": "Append",
            "Plans": [
                _pg_scan(**{"Actual Rows": 3, "Actual Loops": 1}),
                _pg_scan(**{"Actual Rows": 0, "Actual Loops": 0}),
            ],
        }
    )
    assert plan_evidence("postgres", None, plan)["runtime_avoidance"] == "partial"


def test_unsupported_engine_rejected():
    with pytest.raises(ValueError):
        plan_evidence("sqlite", None, None)


def _evidence(predicates, **over):
    base = {
        "static_status": "complete",
        "analyzed_status": "complete",
        "residual_source": "static",
        "residual_predicates": predicates,
        "static_elimination": "retained" if predicates else "unknown",
        "runtime_avoidance": "executed",
        "work": {"rows_scanned": 10},
    }
    return {**base, **over}


def test_compare_retained_when_all_reference_residuals_present():
    text = compare_plans(_evidence(["( a > 1 )"]), _evidence(["a>1", "b<2"]))
    assert text.startswith("retained: 1/1")
    assert "1 challenge-only" in text
    assert "rows_scanned reference=10 challenge=10" in text


def test_compare_partial_and_not_observed_do_not_claim_elimination():
    ref = _evidence(["a>1", "b<2"])
    partial = compare_plans(ref, _evidence(["a>1"]))
    assert partial.startswith("partial: 1/2")
    assert "not proof of elimination" in partial
    absent = compare_plans(ref, _evidence([], static_elimination="eliminated"))
    assert absent.startswith("not observed: 0/2")
    assert "static_elimination reference=retained challenge=eliminated" in absent


def test_compare_inconclusive_on_incomplete_or_empty_baseline():
    ref = _evidence(["a>1"])
    assert compare_plans(ref, _evidence([], static_status="incomplete")).startswith("inconclusive")
    assert compare_plans(_evidence([]), ref).startswith("no residual baseline")
    unavailable = compare_plans(ref, _evidence(["a>1"], work={"rows_scanned": None}))
    assert "rows_scanned unavailable for comparison" in unavailable


def test_compare_normalizes_whitespace_but_not_quoted_literals():
    ref = _evidence(["(s = 'a b')"])
    assert compare_plans(ref, _evidence(["s='a b'"])).startswith("retained")
    assert compare_plans(ref, _evidence(["s='ab'"])).startswith("not observed")


def test_structured_residual_comparison_matches_prose():
    ref = _evidence(["a>1", "b<2"])
    prose, residual = compare_plan_evidence(ref, _evidence(["a>1", "c<3"]))
    assert prose.startswith("partial: 1/2") and "1 challenge-only" in prose
    assert residual == {"status": "compared", "matched": 1, "reference_total": 2, "challenge_only": ["c<3"]}
    assert compare_plan_evidence(ref, _evidence([], static_status="incomplete"))[1] == {"status": "unknown"}
    assert compare_plan_evidence(_evidence([]), ref)[1] == {
        "status": "compared",
        "matched": 0,
        "reference_total": 0,
        "challenge_only": ["a>1", "b<2"],
    }
