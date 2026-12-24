from __future__ import annotations

from typing import Any

import polars as pl
import pytest

from benchbox.core.errors import PlanParseError
from benchbox.core.query_plans.parsers.polars import PolarsQueryPlanParser
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.results.loader import _attach_plan
from benchbox.core.results.query_plan_models import LogicalOperator, QueryPlanDAG
from scripts.verify_seed_intake import _check_operator_fields

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _parse(text: str) -> QueryPlanDAG:
    plan = PolarsQueryPlanParser().parse_explain_output("Q1", text)
    assert plan is not None
    return plan


def _nodes(node: LogicalOperator) -> list[LogicalOperator]:
    return [node, *(found for child in node.children for found in _nodes(child))]


def _of_type(plan: QueryPlanDAG, kind: str) -> list[LogicalOperator]:
    return [node for node in _nodes(plan.logical_root) if node.operator_type.value == kind]


@pytest.fixture
def tables(tmp_path):
    for name, frame in (
        ("orders.orders.1.0123abcd.parquet", pl.DataFrame({"k": [1, 2], "v": [3, 4]})),
        ("region.region.89ef4567.parquet", pl.DataFrame({"k": [1, 2], "n": ["a", "b"]})),
    ):
        frame.write_parquet(tmp_path / name)
    return (
        pl.scan_parquet(tmp_path / "orders.orders.1.0123abcd.parquet"),
        pl.scan_parquet(tmp_path / "region.region.89ef4567.parquet"),
    )


def _query(orders: pl.LazyFrame, region: pl.LazyFrame, *, limit=1, how="inner", value="a", agg="sum") -> pl.LazyFrame:
    total: Any = getattr(pl.col("v"), agg)()
    return (
        orders.join(region.filter(pl.col("n") == value), on="k", how=how)
        .group_by("k")
        .agg(total)
        .sort("v", descending=True)
        .head(limit)
    )


def test_real_explain_output_becomes_the_shared_operator_tree(tables):
    plan = _parse(_query(*tables).explain())

    assert get_parser_for_platform("polars") is not None
    assert sorted(node.table_name for node in _of_type(plan, "Scan")) == ["orders", "region"]
    assert _of_type(plan, "Limit")[0].limit_count == 1
    assert _of_type(plan, "Sort")[0].sort_keys == [{"expr": 'col("v")', "direction": "DESC"}]
    join = _of_type(plan, "Join")[0]
    assert join.join_type.value == "inner"
    assert join.join_conditions == ['col("k") = col("k")']
    aggregate = _of_type(plan, "Aggregate")[0]
    assert aggregate.aggregation_functions == ['col("v").sum()']
    assert aggregate.group_by_keys == ['col("k")']


def test_same_query_explained_twice_has_the_same_fingerprint(tables):
    assert _parse(_query(*tables).explain()).plan_fingerprint == _parse(_query(*tables).explain()).plan_fingerprint


@pytest.mark.parametrize("change", [{"value": "b"}, {"how": "left"}, {"agg": "max"}, {"limit": 2}])
def test_a_different_query_changes_the_fingerprint(tables, change):
    assert _parse(_query(*tables).explain()).plan_fingerprint != (
        _parse(_query(*tables, **change).explain()).plan_fingerprint
    )


def test_row_estimates_do_not_change_the_fingerprint(tables):
    text = _query(*tables).explain()
    assert "ESTIMATED ROWS: 2" in text

    assert _parse(text).plan_fingerprint == _parse(text.replace("ROWS: 2", "ROWS: 600000")).plan_fingerprint


def test_union_cross_join_full_join_slice_and_shared_subplan_parse(tables):
    orders, region = tables
    joined = pl.concat([orders, orders.filter(pl.col("v") > 3)]).join(region, on="k", how="full")
    plan = _parse(
        joined.join(region, how="cross", suffix="_other")
        .group_by("k")
        .len()
        .filter(pl.col("len") > 0)
        .slice(1, 2)
        .explain()
    )

    assert len(_of_type(plan, "Union")) == 1
    assert {node.join_type.value for node in _of_type(plan, "Join")} == {"full", "cross"}
    assert (_of_type(plan, "Limit")[0].offset_count, _of_type(plan, "Limit")[0].limit_count) == (1, 2)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (pl.LazyFrame({"a": [1], "b": [2]}), pl.LazyFrame({"a": [1], "c": [2]})),
        (
            pl.LazyFrame({"a": [1], "b": [2], "c": [3]}).select("a", "b"),
            pl.LazyFrame({"a": [1], "b": [2], "c": [3]}).select("a", "c"),
        ),
    ],
)
def test_in_memory_scans_of_different_columns_have_different_fingerprints(first, second):
    assert _parse(first.explain()).plan_fingerprint != _parse(second.explain()).plan_fingerprint


def test_normalized_fingerprint_masks_literals_but_not_column_names_or_counts(tables):
    orders, region = tables

    def normalized(query: pl.LazyFrame) -> str:
        return _parse(query.explain()).normalized_fingerprint

    assert normalized(region.filter(pl.col("n") == "a")) == normalized(region.filter(pl.col("n") == "b"))
    assert normalized(region.filter(pl.col("n") == "a")) != normalized(region.filter(pl.col("k") == "a"))
    keyed = region.join(region, left_on=pl.col("n").replace("x", "y"), right_on="n")
    assert '"x"' not in str(_of_type(_parse(keyed.explain()), "Join")[0].join_conditions)
    wide = pl.LazyFrame({"a": [1], "b": [2], "c": [3]})
    assert normalized(wide.select("a")) != normalized(pl.LazyFrame({"a": [1], "b": [2]}).select("a"))


@pytest.mark.parametrize(
    "build",
    [
        lambda frame, keep: frame.group_by("k", maintain_order=keep).agg(pl.col("v").sum()),
        lambda frame, keep: frame.unique(maintain_order=keep),
        lambda frame, keep: frame.sort("v", maintain_order=keep),
    ],
)
def test_an_ordering_guarantee_changes_the_fingerprint(tables, build):
    orders, _ = tables

    assert _parse(build(orders, True).explain()).plan_fingerprint != (
        _parse(build(orders, False).explain()).plan_fingerprint
    )


def test_nulls_last_sort_is_distinct_and_accepted_by_seed_intake(tables):
    orders, _ = tables
    plan = _parse(orders.sort("v", nulls_last=True).explain())

    assert plan.plan_fingerprint != _parse(orders.sort("v").explain()).plan_fingerprint
    _check_operator_fields("Q1", plan.logical_root.to_dict())


@pytest.mark.parametrize(
    "text",
    [
        "HCONCAT",
        'FILTER col("a") > 1',
        'DF ["a"]; PROJECT */1 COLUMNS\nSOMETHING NEW',
        "Parquet SCAN [/d/t.parquet]\nPROJECT */1 COLUMNS\nNEW SCAN OPTION: 1",
        'INNER JOIN:\nLEFT PLAN ON: [col("a")]\n  DF ["a"]; PROJECT */1 COLUMNS',
    ],
)
def test_text_with_any_part_not_understood_is_rejected_whole(text):
    with pytest.raises(PlanParseError):
        PolarsQueryPlanParser().parse_explain_output("Q1", text)


def _load(text: str) -> dict[str, Any]:
    result: dict[str, Any] = {"query_id": "Q1"}
    plan = {"platform": "polars", "plan_type": "optimized", "plan_text": text}
    _attach_plan(result, {"plan": plan, "fingerprint": "0" * 64, "fingerprint_kind": "text"})
    return result


def test_saved_text_loads_as_a_tree_with_its_structural_fingerprint(tables):
    text = _query(*tables).explain()

    loaded = _load(text)

    assert loaded["query_plan"].query_id == "Q1"
    assert loaded["plan_fingerprint"] == _parse(text).plan_fingerprint
    assert loaded["query_plan"].raw_explain_output == text
    assert "query_plan_raw" not in loaded


def test_saved_text_that_cannot_be_parsed_stays_text_with_its_text_fingerprint():
    loaded = _load("HCONCAT")

    assert "query_plan" not in loaded
    assert loaded["query_plan_raw"]["plan_text"] == "HCONCAT"
    assert loaded["plan_fingerprint"] == "0" * 64
