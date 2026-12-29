from __future__ import annotations

import json
from decimal import Decimal

import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.sampling import sampling_draws
from benchbox.platforms.clickhouse.adapter import ClickHouseAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_cloud_draw_whitelists_metrics_and_excludes_warmup():
    result = {
        "query_id": "sampling_system",
        "iteration": 1,
        "run_type": "measurement",
        "status": "SUCCESS",
        "first_row": (7, Decimal("12.5"), 1, 2, 4),
        "execution_time_seconds": 0.05,
        "resource_usage": {"bytes_processed": 100, "bytes_billed": 200, "slot_ms": 12, "job_id": "private"},
        "platform_timing": {"cache_hit": False},
    }
    draws = sampling_draws([{**result, "run_type": "warmup"}, {**result, "query_id": "limit"}, result])
    assert draws == [
        {
            "query_id": "sampling_system",
            "iteration": 1,
            "status": "SUCCESS",
            "elapsed_ms": 50,
            "sampled_rows": 7,
            "avg_price": 12.5,
            "flag_a": 1,
            "flag_n": 2,
            "flag_r": 4,
            "bytes_processed": 100,
            "bytes_billed": 200,
            "slot_ms": 12,
            "cache_hit": False,
        }
    ]


@pytest.mark.parametrize("second, expected", [({"read_rows": 5, "read_bytes": 50}, (12, 120)), ({}, (None, None))])
def test_platform_history_supplies_scan_work_only_when_every_request_has_it(second, expected):
    timing = {
        "requests": [
            {"kind": "begin", "fields": {}},
            {"kind": "query", "fields": {"read_rows": 7, "read_bytes": 70}},
            {"kind": "query", "fields": second},
        ]
    }
    (draw,) = sampling_draws(
        [
            {
                "query_id": "sampling_topn",
                "run_type": "measurement",
                "status": "SUCCESS",
                "execution_time_seconds": 0.01,
                "platform_timing": timing,
            }
        ]
    )
    assert (draw.get("rows_scanned"), draw.get("bytes_scanned")) == expected


def _saved_plan(parser, query_id, raw):
    from benchbox.core.results.query_plan_models import QueryPlanDAG

    plan = parser.parse_explain_output(query_id, raw)
    return {"query_id": query_id, "query_plan": QueryPlanDAG.from_dict(json.loads(json.dumps(plan.to_dict())))}


def test_saved_duckdb_plans_separate_topn_from_reading():
    duckdb = pytest.importorskip("duckdb")
    from benchbox.core.analysis.sampling import plan_work
    from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser
    from benchbox.core.read_primitives.sampling_sql import translate_sampling_query

    with duckdb.connect() as con:
        con.execute(
            "CREATE TABLE lineitem AS SELECT i l_orderkey, 1 l_linenumber, 1.5 l_extendedprice, 'A' l_returnflag "
            "FROM range(5000) t(i)"
        )
        saved = []
        for query_id in ("sampling_full_scan", "sampling_limit", "sampling_random_topn", "sampling_topn"):
            sql = f"EXPLAIN (ANALYZE, FORMAT JSON) {translate_sampling_query(query_id, 'duckdb')}"
            saved.append(_saved_plan(DuckDBQueryPlanParser(), query_id, con.execute(sql).fetchone()[1]))
    work = plan_work(saved)
    assert work["sampling_full_scan"].operator is None
    assert "LIMIT" in work["sampling_limit"].operator
    assert work["sampling_random_topn"].operator == work["sampling_topn"].operator == "TOP_N (K=100)"
    assert work["sampling_full_scan"].rows_read == work["sampling_random_topn"].rows_read == 5000


@pytest.mark.parametrize(
    "scan, rows_read",
    [
        ({"Node Type": "Seq Scan", "Actual Rows": 100, "Rows Removed by Filter": 900, "Actual Loops": 1}, 1000),
        ({"Node Type": "Seq Scan", "Actual Rows": 20058, "Actual Loops": 3}, None),
        ({"Node Type": "Seq Scan", "Actual Rows": 20058.33, "Actual Loops": 3}, 60175),
        ({"Node Type": "Seq Scan", "Actual Rows": 5.0, "Rows Removed by Filter": 7, "Actual Loops": 3}, None),
        ({"Node Type": "Seq Scan", "Plan Rows": 1000}, None),
        ({"Node Type": "Sample Scan", "Actual Rows": 10, "Actual Loops": 1}, None),
        (
            {
                "Node Type": "Bitmap Heap Scan",
                "Actual Rows": 1000,
                "Actual Loops": 1,
                "Plans": [{"Node Type": "Bitmap Index Scan", "Actual Rows": 1000, "Actual Loops": 1}],
            },
            1000,
        ),
    ],
)
def test_saved_postgresql_plans_count_rows_read_not_rows_kept(scan, rows_read):
    from benchbox.core.analysis.sampling import plan_work
    from benchbox.core.query_plans.parsers.postgresql import PostgreSQLQueryPlanParser

    table = {**scan, "Relation Name": "lineitem"}
    sort = {"Node Type": "Sort", "Sort Key": ["l_orderkey"], "Sort Method": "top-N heapsort", "Plans": [table]}
    limit = {"Node Type": "Limit", "Plans": [{**sort, "Actual Rows": 100}]}
    subquery = {"Node Type": "Subquery Scan", "Actual Rows": 100, "Actual Loops": 1, "Plans": [limit]}
    raw = json.dumps([{"Plan": {"Node Type": "Aggregate", "Plans": [subquery]}}])
    work = plan_work([_saved_plan(PostgreSQLQueryPlanParser(), "sampling_topn", raw)])
    assert (work["sampling_topn"].operator, work["sampling_topn"].rows_read) == ("top-N heapsort", rows_read)


@pytest.mark.parametrize("with_native_scan", [False, True])
def test_sampled_citus_worker_is_not_a_query_total(with_native_scan):
    from benchbox.core.analysis.sampling import plan_work
    from benchbox.core.query_plans.parsers.postgresql import PostgreSQLQueryPlanParser

    scan = {"Node Type": "Seq Scan", "Relation Name": "items_4", "Actual Rows": 12, "Actual Loops": 1}
    worker = {"Plan": {"Node Type": "Sort", "Sort Method": "top-N heapsort", "Plans": [scan]}}
    job = {"Task Count": 8, "Tasks Shown": "One of 8", "Tasks": [{"Remote Plan": [[worker]]}]}
    distributed = {
        "Node Type": "Custom Scan",
        "Custom Plan Provider": "Citus Adaptive",
        "Distributed Query": {"Job": job},
    }
    branches = [distributed, {**scan, "Relation Name": "local"}] if with_native_scan else [distributed]
    raw = json.dumps([{"Plan": {"Node Type": "Limit", "Plans": branches}}])
    saved = _saved_plan(PostgreSQLQueryPlanParser(), "sampling_limit", raw)
    visible = saved["query_plan"].logical_root.children[0].children[0].children[0]
    assert visible.physical_operator.properties["actual_rows"] == 12
    work = plan_work([saved])["sampling_limit"]
    assert work.operator == "Limit"
    assert work.rows_read is None


def test_clickhouse_category_respects_physical_key_and_dialect(monkeypatch):
    class Catalog:
        def execute(self, sql):
            assert "sampling_key" in sql and "system.tables" in sql
            return [(key,)]

    adapter = ClickHouseAdapter.__new__(ClickHouseAdapter)
    adapter.verbose = False
    adapter.deployment_mode = "local"
    benchmark = ReadPrimitivesBenchmark()
    sampling = benchmark.get_queries_by_category("sampling")
    monkeypatch.setattr(benchmark.query_manager, "get_all_queries", lambda: sampling)
    for key in ("", "intHash32(l_orderkey)"):
        queries = adapter._get_dialect_queries(benchmark, "read_primitives", Catalog())
        selected = adapter._filter_queries(queries, benchmark, "read_primitives", {"categories": ["sampling"]})
        assert ("sampling_key" in selected) == bool(key)
        assert "sampling_system" not in selected
        assert "randCanonical()" in selected["sampling_random_filter"]
