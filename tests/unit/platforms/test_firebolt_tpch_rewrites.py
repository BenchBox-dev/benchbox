from __future__ import annotations

import pytest

import benchbox.sql_compat.rules.query_adapter.firebolt_query_rewrites
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.platforms.firebolt_tpch_rewrites import FIREBOLT_TPCH_REWRITES, rewrite_firebolt_tpch_query
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.registry import REGISTRY

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _tpch(query_id: int) -> str:
    return TPCHBenchmark(scale_factor=0.01).get_query(query_id, dialect="postgres")


def test_registry_rules_name_the_same_fork_rewrites():
    registered = {
        key[3]: entry.decision.payload.transformer_id
        for key, entry in REGISTRY.all_rules()
        if key[:3] == (Phase.QUERY_ADAPTER, "firebolt", "tpch")
    }
    assert registered == {query_id: name for query_id, (name, _) in FIREBOLT_TPCH_REWRITES.items()}


def test_q8_divides_as_double():
    assert "AS DOUBLE PRECISION) / SUM(volume)" in rewrite_firebolt_tpch_query(_tpch(8), "8")


def test_q16_not_in_becomes_not_exists():
    rewritten = rewrite_firebolt_tpch_query(_tpch(16), "Q16")
    assert "NOT EXISTS" in rewritten
    assert "NOT ps_suppkey IN" not in rewritten


def test_other_queries_are_left_alone():
    query = _tpch(1)
    assert rewrite_firebolt_tpch_query(query, "1") == query
