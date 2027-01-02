from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.results.query_plan_models import (
    LogicalOperator,
    LogicalOperatorType,
    get_operator_type_str,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"


def _load(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _shape(root: LogicalOperator, counted_types: set[str]) -> dict[str, int]:
    counts = dict.fromkeys(counted_types, 0)

    def walk(node: LogicalOperator, under_aggregate: bool) -> None:
        node_type = get_operator_type_str(node.operator_type, warn_unknown=False)
        is_aggregate = node_type == LogicalOperatorType.AGGREGATE.value
        if node_type in counts and not (is_aggregate and under_aggregate):
            counts[node_type] += 1
        is_wrapper = node_type == LogicalOperatorType.OTHER.value
        for child in node.children:
            walk(child, is_aggregate or (is_wrapper and under_aggregate))

    walk(root, False)
    return counts


_CORPUS: dict[str, dict] = {
    "tpch_join_aggregate": {
        "invariant": {
            LogicalOperatorType.SCAN.value: 2,
            LogicalOperatorType.JOIN.value: 1,
            LogicalOperatorType.AGGREGATE.value: 1,
        },
        "fixtures": {
            "clickhouse": "clickhouse_explain_plan_sample.txt",
            "trino": "trino_explain_sample.json",
            "presto": "presto_explain_sample.json",
            "spark": "spark_explain_sample.txt",
            "snowflake": "snowflake_explain_sample.json",
            "databend": "databend_explain_sample.txt",
            "doris": "doris_shape_plan_sample.txt",
            "singlestore": "singlestore_explain_sample.txt",
            "firebolt": "firebolt_explain_sample.txt",
            "duckdb": "motherduck_duckdb_explain_sample.json",
        },
    },
}


def _corpus_cases():
    cases = []
    for query_id, spec in _CORPUS.items():
        for engine, fixture in spec["fixtures"].items():
            cases.append(pytest.param(query_id, engine, fixture, id=f"{query_id}-{engine}"))
    return cases


class TestCrossEngineConformanceCorpus:
    @pytest.mark.parametrize("query_id, engine, fixture", _corpus_cases())
    def test_engine_meets_backbone_invariant(self, query_id, engine, fixture):
        invariant = _CORPUS[query_id]["invariant"]
        dag = get_parser_for_platform(engine).parse_explain_output(query_id, _load(fixture))
        assert dag is not None, f"{engine} fixture {fixture} failed to parse"

        counts = _shape(dag.logical_root, set(invariant))
        assert counts == invariant, (
            f"{engine} backbone {counts} does not meet the {query_id} invariant {invariant}. "
            "A parser's operator harmonization changed; justify it or fix the mapping."
        )

    @pytest.mark.parametrize("query_id", sorted(_CORPUS))
    def test_raw_fingerprints_remain_per_engine_distinct(self, query_id):
        fingerprints = {}
        for engine, fixture in _CORPUS[query_id]["fixtures"].items():
            dag = get_parser_for_platform(engine).parse_explain_output(query_id, _load(fixture))
            fingerprints[engine] = dag.plan_fingerprint

        assert len(set(fingerprints.values())) == len(fingerprints), (
            "Raw per-engine fingerprints unexpectedly collided across engines; "
            "the raw fingerprint is documented as NOT cross-engine comparable."
        )


def _fingerprint(engine: str, text: str) -> str | None:
    return get_parser_for_platform(engine).parse_explain_output("q", text).plan_fingerprint


def _databend_shape(name: str) -> str:
    return json.loads(_load("databend_shapes_captured.json"))["plans"][name]


def _edit(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


def test_constructed_singlestore_projection_changes_are_compared():
    plan = _load("singlestore_captured_join.txt")
    printed = "[c.c_name, o.o_total]"
    for changed in ("[c.c_id, o.o_total]", "[c.c_name, (o.o_total * 2) AS x]", "[o.o_total, c.c_name]"):
        assert _fingerprint("singlestore", plan) != _fingerprint("singlestore", _edit(plan, printed, changed)), changed


def test_constructed_doris_window_step_changes_are_compared():
    plan = _load("doris_verbose_captured_window.txt")
    for old, new in (
        ("functions: [sum(", "functions: [max("),
        ("partition by: o_cust[#4]", "partition by: o_id[#3]"),
        ("ASC NULLS FIRST", "DESC NULLS LAST"),
        ("AND CURRENT ROW", "AND UNBOUNDED FOLLOWING"),
    ):
        assert _fingerprint("doris", plan) != _fingerprint("doris", _edit(plan, old, new)), new


def test_constructed_databend_details_are_compared():
    join = _load("databend_captured_join.txt")
    aggregate = _load("databend_captured_aggregate.txt")
    window = _databend_shape("window")
    for plan, old, new in (
        (join, "keys is null equal: [false]", "keys is null equal: [true]"),
        (join, "keys is null equal: [false]", "keys is null equal: [unknown]"),
        (aggregate, "[SUM(o_total) (#3), orders.o_cust (#1)]", "[SUM(o_total) (#3)]"),
        (window, "~ CurrentRow]", "~ Following(None)]"),
    ):
        assert _fingerprint("databend", plan) != _fingerprint("databend", _edit(plan, old, new)), new

    multikey = _load("databend_captured_join_multikey.txt")
    first, second = (
        _fingerprint("databend", _edit(multikey, "[false, false]", flags))
        for flags in ("[true, false]", "[false, true]")
    )
    assert first != second


def test_constructed_semi_and_anti_join_side_is_compared():
    shape = _load("doris_captured_join.txt")
    cases = [
        ("databend", _databend_shape("semi"), "LEFT SEMI", "RIGHT SEMI"),
        ("databend", _edit(_databend_shape("semi"), "LEFT SEMI", "LEFT ANTI"), "LEFT ANTI", "RIGHT ANTI"),
        ("doris", _load("doris_verbose_captured_semi_join.txt"), "LEFT SEMI JOIN", "RIGHT SEMI JOIN"),
        ("doris", _load("doris_verbose_captured_anti_join.txt"), "LEFT ANTI JOIN", "RIGHT ANTI JOIN"),
    ]
    cases += [
        ("doris", _edit(shape, "INNER_JOIN", f"LEFT_{kind}_JOIN"), f"LEFT_{kind}_JOIN", f"RIGHT_{kind}_JOIN")
        for kind in ("SEMI", "ANTI")
    ]
    for engine, plan, left, right in cases:
        assert _fingerprint(engine, plan) != _fingerprint(engine, _edit(plan, left, right)), right


def test_constructed_singlestore_user_names_shaped_like_generated_ones_are_compared():
    plan = _load("singlestore_captured_scan_filter.txt")
    for old, new in (
        (
            "lpv.orders, SORT",
            "lpv.sales_2023 AS sales_2023, SORT",
        ),
        ("orders.o_total > (100", "orders.remote_1 > (100"),
        ("orders.o_total > (100", "remote_1 > (100"),
        ("lpv.orders, SORT", "lpv.remote_1, SORT"),
    ):
        changed = new.replace("_2023", "_2024").replace("remote_1", "remote_2")
        assert _fingerprint("singlestore", _edit(plan, old, new)) != _fingerprint(
            "singlestore", _edit(plan, old, changed)
        ), new
    year = _edit(plan, "lpv.orders, SORT", "lpv.sales AS sales_2023, SORT")
    year = _edit(year, "orders.o_total > (100", "sales_2023.o_total > (100")
    assert _fingerprint("singlestore", year) != _fingerprint("singlestore", year.replace("sales_2023", "sales_2024"))


def test_constructed_databend_typed_frame_bounds_are_literals():
    window = _databend_shape("window")

    def parse(bound: str):
        text = _edit(window, "Preceding(None) ~ CurrentRow", f"Preceding(Some({bound})) ~ CurrentRow")
        return get_parser_for_platform("databend").parse_explain_output("q", text)

    for first, second in (("2_u64", "3_u64"), ("100_i64", "200_i64"), ("1.5_d64(2, 1)", "2.5_d64(2, 1)")):
        assert parse(first).plan_fingerprint != parse(second).plan_fingerprint, first
        assert parse(first).normalized_fingerprint == parse(second).normalized_fingerprint, first


def test_constructed_names_ending_in_a_rank_are_not_confused_with_ranked_ids():
    databend = _load("databend_captured_join.txt")
    ranked, named = (
        _edit(databend, "filters: []", f"filters: [{text}]")
        for text in ("o.x (#2) > o.x (#7)", "o.x#1 (#2) > o.x#2 (#7)")
    )
    assert _fingerprint("databend", ranked) != _fingerprint("databend", named)

    join = _load("doris_verbose_captured_join.txt")
    ranked = _edit(join, "(o_cust[#8] = c_id[#3])", "(o_total[#7] = o_total[#9])")
    named = _edit(join, "(o_cust[#8] = c_id[#3])", "(o_total#1[#30] = o_total#2[#31])")
    named = _edit(
        named,
        "SlotDescriptor{id=0,",
        "SlotDescriptor{id=30, col=o_total#1, }\n  SlotDescriptor{id=31, col=o_total#2, }\n  SlotDescriptor{id=0,",
    )
    assert _fingerprint("doris", ranked) != _fingerprint("doris", named)


def test_constructed_doris_null_aware_anti_join_differs_from_anti_join():
    for plan, plain, null_aware in (
        (_load("doris_verbose_captured_anti_join.txt"), "LEFT ANTI JOIN", "NULL AWARE LEFT ANTI JOIN"),
        (_edit(_load("doris_captured_join.txt"), "INNER_JOIN", "LEFT_ANTI_JOIN"), "LEFT_ANTI", "NULL_AWARE_LEFT_ANTI"),
    ):
        assert _fingerprint("doris", plan) != _fingerprint("doris", _edit(plan, plain, null_aware)), null_aware


def test_doris_nested_loop_predicates_and_verbose_output_names_are_compared():
    join = "NestedLoopJoin[INNER_JOIN](a.o_total > c.c_id)((cast(o_total as BIGINT) + cast(c_id as BIGINT)) > 5)"
    original = _fingerprint("doris", join)
    assert original != _fingerprint("doris", join.replace("> 5", "< 5"))
    assert original != _fingerprint("doris", join.replace("> c.c_id", "< c.c_id"))
    verbose = _load("doris_verbose_captured_anti_join.txt")
    assert _fingerprint("doris", verbose) != _fingerprint(
        "doris", _edit(verbose, "OUTPUT EXPRS:\n    o_id[#11]", "OUTPUT EXPRS:\n    alias_id[#11]")
    )


def test_databend_grouping_sets_preserve_each_tuple_and_the_empty_set():
    sets = "AggregateExpand\n├── grouping sets: [(o_cust, o_total), (o_cust), ()]"
    root = get_parser_for_platform("databend").parse_explain_output("q", sets).logical_root
    assert root.group_by_keys == ["(o_cust, o_total)", "(o_cust)", "()"]
    cube = "AggregateExpand\n├── grouping sets: [(), (o_cust), (o_total), (o_cust, o_total)]"
    assert _fingerprint("databend", sets) != _fingerprint("databend", cube)


def test_constructed_doris_join_predicates_set_operands_and_grouping_sets_are_compared():
    join = _load("doris_verbose_captured_join.txt")
    anchor = "equal join conjunct: (o_cust[#8] = c_id[#3])"

    def with_line(line: str) -> str | None:
        return _fingerprint("doris", _edit(join, anchor, f"{anchor}\n  |  {line}"))

    for label in ("other join predicates", "mark join predicates", "other predicates", "join conjuncts"):
        assert with_line(f"{label}: (o_total[#7] > 5)") != with_line(f"{label}: (o_total[#7] < 5)"), label
    assert with_line("other predicates: (o_total[#7] > o_total[#9])") != with_line(
        "other predicates: (o_total[#9] > o_total[#7])"
    )

    for name in ("except", "intersect", "union"):
        plan = _load(f"doris_verbose_captured_{name}.txt")
        assert _fingerprint("doris", plan) != _fingerprint("doris", _edit(plan, "|      c_id[#", "|      c_region[#"))

    window = _load("doris_verbose_captured_window.txt")
    first, second = (
        _fingerprint("doris", _edit(window, "functions:", f"repeat: repeat 2 lines {sets}\n  |  functions:"))
        for sets in ("[[3, 4], [3]]", "[[3, 4], [4]]")
    )
    assert first != second


def test_constructed_databend_step_output_columns_are_compared_without_their_order():
    join = _load("databend_captured_join.txt")
    printed = "[o.o_total (#2), c.c_name (#4)]"
    assert _fingerprint("databend", join) != _fingerprint("databend", _edit(join, printed, printed[:-1] + ", x (#9)]"))
    assert _fingerprint("databend", join) != _fingerprint(
        "databend", _edit(join, printed, "[o.o_total (#2), o.o_cust (#1)]")
    )
    assert _fingerprint("databend", join) == _fingerprint(
        "databend", _edit(join, printed, "[c.c_name (#4), o.o_total (#2)]")
    )
    union = _load("databend_captured_union.txt")
    assert _fingerprint("databend", union) != _fingerprint("databend", _edit(union, "[o_id (#6)]", "[c_id (#6)]"))
    top = _databend_shape("base")
    changed = _edit(top, "o.o_orderpriority (#5)]", "o.o_orderdate (#4)]")
    assert _fingerprint("databend", top) != _fingerprint("databend", changed)


def test_constructed_doris_mark_join_differs_from_filtering_join():
    plan = _load("doris_verbose_captured_anti_join.txt")
    assert _fingerprint("doris", plan) != _fingerprint("doris", _edit(plan, "isMarkJoin: false", "isMarkJoin: true"))


def test_constructed_databend_columns_differing_only_by_id_stay_distinct():
    plan = _load("databend_captured_join.txt")
    first, second = (
        _fingerprint("databend", _edit(plan, "filters: []", f"filters: [o.o_total (#{a}) > o.o_total (#{b})]"))
        for a, b in ((2, 7), (7, 2))
    )
    assert first != second


def test_constructed_repeats_with_other_ids_and_estimates_match():
    def shifted(pattern: str, text: str) -> str:
        return re.sub(pattern, lambda match: f"{match[1]}{int(match[2]) + 40}", text)

    def repeat(engine: str, text: str) -> str:
        if engine == "databend":
            return shifted(r"(\(#)(\d+)", text).replace("estimated rows: ", "estimated rows: 9")
        if engine == "doris":
            text = shifted(r"(\[#|SlotDescriptor\{id=)(\d+)", text)
            return text.replace("cardinality=", "cardinality=9").replace("tabletList=", "tabletList=9")
        text = shifted(r"(remote_|AS c_)(\d+)", text)
        return shifted(r"(c_)(0)(?=\.)", text).replace("est_rows:", "est_rows:9")

    cases = [
        (path.name.split("_")[0], path.read_text(encoding="utf-8")) for path in _FIXTURES.glob("d*_captured_*.txt")
    ]
    cases += [
        ("singlestore", path.read_text(encoding="utf-8")) for path in _FIXTURES.glob("singlestore_captured_*.txt")
    ]
    cases += [("databend", _databend_shape(name)) for name in ("semi", "window", "rangejoin", "agg")]
    for engine, plan in cases:
        if engine in ("databend", "doris", "singlestore"):
            assert _fingerprint(engine, plan) == _fingerprint(engine, repeat(engine, plan)), plan[:200]
