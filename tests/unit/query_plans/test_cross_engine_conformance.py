from __future__ import annotations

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
