from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import sqlite3
from datetime import datetime
from functools import cache
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from benchbox.core.execution_engine import unmeasured_statements
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform, get_parser_registry
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.schema import build_plans_payload
from benchbox.platforms.base.adapter import PlatformAdapter
from benchbox.platforms.base.result_capture import _run_explain
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from scripts.verify_seed_intake import check_plans

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CASE_ROOT = Path(__file__).with_name("parser_conformance")

UNVERIFIED_PARSERS = {
    "AzureSynapseQueryPlanParser",
    "BigQueryQueryPlanParser",
    "ClickHouseQueryPlanParser",
    "DatabendQueryPlanParser",
    "DorisQueryPlanParser",
    "FabricWarehouseQueryPlanParser",
    "FireboltQueryPlanParser",
    "PolarsQueryPlanParser",
    "PostgreSQLQueryPlanParser",
    "PrestoTrinoQueryPlanParser",
    "QuestDBQueryPlanParser",
    "RedshiftQueryPlanParser",
    "SingleStoreQueryPlanParser",
    "SnowflakeQueryPlanParser",
    "SparkQueryPlanParser",
}

FIELDS = (
    "table",
    "filter",
    "join_type",
    "join_condition",
    "group_keys",
    "aggregates",
    "sort_keys",
    "limit",
)
SHAPES = (
    "filter",
    "inner",
    "left",
    "semi",
    "anti",
    "two_column_join",
    "group_two_aggregates",
    "order_by",
    "limit",
    "top_n",
    "union",
    "subquery",
)
CHANGES = {
    "filter": ("filter", "filter", "filter_changed"),
    "inner_to_left": ("join_type", "inner", "left"),
    "semi_to_anti": ("join_type", "semi", "anti"),
    "aggregate": ("aggregates", "group_two_aggregates", "aggregate_changed"),
    "sort_direction": ("sort_keys", "order_by", "order_changed"),
    "limit": ("limit", "limit", "limit_changed"),
}
ENTRY_FIELDS = (
    "fingerprint",
    "fingerprint_version",
    "fingerprint_kind",
    "plan_format",
    "run_type",
    "iteration",
    "stream",
)

CASES = {path.parent.name: json.loads(path.read_text(encoding="utf-8")) for path in CASE_ROOT.glob("*/case.json")}


def _raw(engine: str, shape: str) -> str:
    return (CASE_ROOT / engine / f"{shape}.txt").read_text(encoding="utf-8")


def _parse(engine: str, shape: str):
    return get_parser_for_platform(CASES[engine]["platform"]).parse_explain_output(shape, _raw(engine, shape))


def _fields(plan) -> dict[str, list]:
    found: dict[str, list] = {name: [] for name in FIELDS}

    def walk(node) -> None:
        if node.table_name:
            found["table"].append(node.table_name)
        if node.join_type:
            found["join_type"].append(str(getattr(node.join_type, "value", node.join_type)))
        if node.limit_count is not None:
            found["limit"].append(node.limit_count)
        found["filter"] += node.filter_expressions or []
        found["join_condition"] += node.join_conditions or []
        found["group_keys"] += node.group_by_keys or []
        found["aggregates"] += node.aggregation_functions or []
        found["sort_keys"] += [[key["expr"], key["direction"]] for key in node.sort_keys or []]
        for child in node.children:
            walk(child)

    walk(plan.logical_root)
    return found


def _assert_field(name: str, actual: list, expected: list) -> None:
    if name in ("table", "join_type"):
        assert sorted(actual) == sorted(expected)
    elif name == "limit":
        assert set(actual) == set(expected)
    elif name == "sort_keys":
        assert [direction for _, direction in actual] == [direction for _, direction in expected], actual
        assert all(want in got for (got, _), (want, _) in zip(actual, expected)), actual
    else:
        assert all(any(want in got for got in actual) for want in expected), actual
        assert all(any(want in got for want in expected) for got in actual), actual


def _params(rows: list[tuple[str, str, tuple]]) -> list:
    params = []
    for engine, check, values in rows:
        reason = CASES[engine]["known_gaps"].get(check)
        marks = [pytest.mark.xfail(strict=True, reason=reason)] if reason else []
        params.append(pytest.param(engine, *values, id=f"{engine}-{check}", marks=marks))
    return params


def test_every_registered_parser_has_real_output_or_is_listed_unverified():
    registry = get_parser_registry()
    registered = {
        name for platform in registry.get_all_platforms() for _, name in registry.get_parser_versions(platform)
    }
    covered = {case["parser"] for case in CASES.values()}

    assert registered - covered - UNVERIFIED_PARSERS == set()


@pytest.mark.parametrize("engine", sorted(CASES))
def test_case_is_complete(engine):
    case = CASES[engine]
    checks = {f"{shape}.{field}" for shape in case["shapes"] for field in FIELDS}
    checks |= {f"change.{name}" for name in CHANGES} | {"declaration"}

    assert type(get_parser_for_platform(case["platform"])).__name__ == case["parser"]
    assert case["engine_version"] and case["source"]
    assert set(SHAPES) <= set(case["shapes"])
    assert set(case["not_printed"]) <= set(FIELDS)
    assert set(case.get("printed_in", {})) <= set(case["not_printed"])
    assert all(set(shapes) <= set(case["shapes"]) for shapes in case.get("printed_in", {}).values())
    assert set(case["known_gaps"]) <= checks


@pytest.mark.parametrize(
    "engine",
    _params([(engine, "declaration", ()) for engine in sorted(CASES)]),
)
def test_parser_declares_the_fields_its_engine_does_not_print(engine):
    parser = get_parser_for_platform(CASES[engine]["platform"])

    assert set(parser.FIELDS_NOT_PRINTED) == set(CASES[engine]["not_printed"])


@pytest.mark.parametrize(
    ("engine", "shape", "field"),
    _params(
        [
            (engine, f"{shape}.{field}", (shape, field))
            for engine, case in sorted(CASES.items())
            for shape in case["shapes"]
            for field in FIELDS
        ]
    ),
)
def test_field_matches_engine_output(engine, shape, field):
    case = CASES[engine]
    actual = _fields(_parse(engine, shape))[field]
    markers = case["not_printed"].get(field)
    printed_here = shape in case.get("printed_in", {}).get(field, ())
    if markers is not None:
        found = [marker for marker in markers if re.search(marker, _raw(engine, shape), re.IGNORECASE)]
        assert bool(found) == printed_here, found
    if markers is None or printed_here:
        _assert_field(field, actual, case["shapes"][shape]["expect"].get(field, []))
    else:
        assert actual == []


@pytest.mark.parametrize(
    ("engine", "change"),
    _params(
        [
            (engine, f"change.{change}", (change,))
            for engine, case in sorted(CASES.items())
            for change, (field, _, _) in CHANGES.items()
            if field not in case["not_printed"]
        ]
    ),
)
def test_changing_the_query_changes_the_fingerprint(engine, change):
    _, before, after = CHANGES[change]

    assert _parse(engine, before).plan_fingerprint != _parse(engine, after).plan_fingerprint


@pytest.mark.parametrize("engine", sorted(CASES))
def test_parsing_twice_gives_the_same_plan(engine):
    for shape in CASES[engine]["shapes"]:
        assert _parse(engine, shape).to_dict() == _parse(engine, shape).to_dict(), shape


def _row(query_id: str, **extra) -> dict:
    return {
        "query_id": query_id,
        "status": "SUCCESS",
        "execution_time_seconds": 0.01,
        "rows_returned": 1,
        "iteration": 1,
        "stream_id": 0,
        "run_type": "measurement",
        **extra,
    }


def _export(directory: Path, platform: str, rows: list[dict], stats: tuple) -> tuple[dict, dict, BenchmarkResults]:
    captured, failures, errors = stats
    result = BenchmarkResults(
        benchmark_name="conformance",
        platform=platform,
        scale_factor=1.0,
        execution_id="conformance",
        timestamp=datetime(2026, 1, 1),
        duration_seconds=1.0,
        total_queries=len(rows),
        successful_queries=len(rows),
        failed_queries=0,
        query_results=rows,
        query_plans_captured=captured,
        plan_capture_failures=failures,
        plan_capture_errors=errors,
    )
    result.output_filename = "run.json"
    ResultExporter(output_dir=directory, anonymize=True).export_result(result, formats=["json"])
    primary = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    companion = json.loads(next(directory.glob("*.plans.json")).read_text(encoding="utf-8"))
    loaded, _ = load_result_file(directory / "run.json")
    return primary, companion, loaded


@cache
def _published(engine: str, directory: Path) -> tuple[dict, dict, BenchmarkResults]:
    rows = []
    for shape in CASES[engine]["shapes"]:
        plan = _parse(engine, shape)
        rows.append(_row(shape, query_plan=plan, plan_fingerprint=plan.plan_fingerprint))
    return _export(directory, CASES[engine]["platform"], rows, (len(rows), 0, []))


@pytest.mark.parametrize("engine", sorted(CASES))
def test_entry_survives_save_public_export_and_reload(engine, tmp_path):
    primary, companion, loaded = _published(engine, tmp_path)

    check_plans(primary, companion)
    assert companion["fields_not_printed"] == sorted(CASES[engine]["not_printed"])
    reloaded = {row["query_id"].lower(): row for row in loaded.query_results}
    assert len(reloaded) == len(CASES[engine]["shapes"])
    for key, entry in companion["queries"].items():
        assert [name for name in ENTRY_FIELDS if name not in entry] == [], key
        assert "raw_explain_output" not in entry["plan"], key
        row = reloaded[entry["plan"]["query_id"].lower()]
        assert row["plan_fingerprint"] == entry["fingerprint"], key
        assert _fields(row["query_plan"]) == _fields(_parse(engine, entry["plan"]["query_id"])), key


def _with_null_order(engine: str, placement: str):
    text = _raw(engine, "order_by")
    if engine == "cedardb":
        text = re.sub(
            r'"descending":\s*true', f'"descending":true,"nullsAreInfimum":{str(placement == "LAST").lower()}', text
        )
    else:
        text = re.sub(r"\b(DESC)\b(?: NULLS (?:FIRST|LAST))?", rf"\1 NULLS {placement}", text, flags=re.IGNORECASE)
    return get_parser_for_platform(CASES[engine]["platform"]).parse_explain_output(placement, text)


@pytest.mark.parametrize("engine", sorted(name for name in CASES if "sort_keys" not in CASES[name]["not_printed"]))
def test_null_order_changes_the_fingerprint_and_passes_seed_intake(engine, tmp_path):
    plans = [_with_null_order(engine, placement) for placement in ("FIRST", "LAST")]
    rows = [_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint) for plan in plans]

    primary, companion, _ = _export(tmp_path, CASES[engine]["platform"], rows, (2, 0, []))

    check_plans(primary, companion)
    assert plans[0].plan_fingerprint != plans[1].plan_fingerprint
    assert [direction for _, direction in _fields(plans[1])["sort_keys"]][0] == "DESC"


def test_cedardb_string_literals_are_normalized_in_filters_and_lists():
    raw = (CASE_ROOT.parents[2] / "fixtures" / "query_plans" / "cedardb_captured_tpcds41.txt").read_text(
        encoding="utf-8"
    )
    parser = get_parser_for_platform("cedardb")
    before = parser.parse_explain_output("q", raw)
    after = parser.parse_explain_output("q", raw.replace('"petite"', '"it\'s"').replace('"Men"', '"Women"'))

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint == after.normalized_fingerprint


def _duckdb():
    duckdb = pytest.importorskip("duckdb")
    return DuckDBAdapter(database_path=":memory:", capture_plans=True), duckdb.connect()


def _sqlite():
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    return SQLiteAdapter(database_path=":memory:", capture_plans=True), connection


def _capture(
    adapter, connection, tmp_path: Path, queries: dict[str, str], after_measurement: bool
) -> tuple[dict, BenchmarkResults]:
    adapter._plan_capture_phase_active = after_measurement
    adapter._phase_recorded_queries = {}
    rows = []
    for query_id, sql in queries.items():
        row = _row(query_id)
        adapter._merge_plan_capture_into_result(row, connection, sql, query_id)
        rows.append(row)
    if after_measurement:
        adapter._plan_capture_phase_active = False
        adapter._capture_plans_post_measurement(connection, dict(adapter._phase_recorded_queries), rows)
    primary, companion, loaded = _export(tmp_path, adapter.platform_name, rows, adapter._plan_capture_stats(rows))
    check_plans(primary, companion)
    return companion, loaded


@pytest.mark.parametrize("after_measurement", [False, True], ids=["per-query", "after-measurement"])
@pytest.mark.parametrize("engine", [_duckdb, _sqlite], ids=["duckdb", "sqlite"])
def test_capture_saves_plans_and_the_real_explain_failure(engine, after_measurement, tmp_path):
    adapter, connection = engine()
    connection.execute("CREATE TABLE orders(o_id INTEGER)")

    queries = {"1": "SELECT o_id FROM orders", "2": "SELECT o_id FROM absent_table"}
    companion, loaded = _capture(adapter, connection, tmp_path, queries, after_measurement)

    assert loaded.query_plans_captured == 1
    (entry,) = companion["queries"].values()
    assert [name for name in ENTRY_FIELDS if name not in entry] == []
    (error,) = companion["errors"]
    assert error["query_id"] == "2"
    assert error["reason"] == "explain_failed"
    assert "absent_table" in error["error"]


class _NoPlanCapture(DuckDBAdapter):
    get_query_plan = PlatformAdapter.get_query_plan
    get_query_plan_parser = PlatformAdapter.get_query_plan_parser


@pytest.mark.parametrize("calls_capture", [True, False], ids=["calls-capture", "never-calls-capture"])
def test_platform_without_plan_capture_records_not_supported(calls_capture, tmp_path):
    adapter = _NoPlanCapture(database_path=":memory:", capture_plans=True)
    rows = [_row("1")]
    if calls_capture:
        adapter._merge_plan_capture_into_result(rows[0], None, "SELECT 1", "1")

    primary, companion, _ = _export(tmp_path, adapter.platform_name, rows, adapter._plan_capture_stats(rows))

    check_plans(primary, companion)
    assert companion["queries"] == {}
    (error,) = companion["errors"]
    assert error["reason"] == "not_supported"
    assert error["error"].startswith("not supported")


def test_warmup_executions_are_not_captured_or_saved(tmp_path):
    adapter, connection = _duckdb()
    warmup = _row("1", iteration=0, run_type="warmup")
    with unmeasured_statements():
        adapter._merge_plan_capture_into_result(warmup, connection, "SELECT 1", "1")
    assert "query_plan" not in warmup

    plan = _parse("duckdb", "filter")
    rows = [
        _row("1", iteration=0, run_type="warmup", query_plan=plan, plan_fingerprint=plan.plan_fingerprint),
        _row("2", query_plan=plan, plan_fingerprint=plan.plan_fingerprint),
    ]
    stats = adapter._plan_capture_stats(rows)
    result = BenchmarkResults(
        benchmark_name="conformance",
        platform="DuckDB",
        scale_factor=1.0,
        execution_id="warmup",
        timestamp=datetime(2026, 1, 1),
        duration_seconds=1.0,
        total_queries=2,
        successful_queries=2,
        failed_queries=0,
        query_results=rows,
        query_plans_captured=stats[0],
    )

    payload = build_plans_payload(result)

    assert payload["plans_captured"] == 1
    assert [entry["run_type"] for entry in payload["queries"].values()] == ["measurement"]


@pytest.mark.parametrize(("platform", "expected"), [("duckdb", []), ("postgresql", ["limit"]), ("snowflake", None)])
def test_header_tells_an_empty_field_list_from_an_unknown_one(platform, expected, tmp_path):
    plan = _parse("duckdb", "filter")
    plan.platform = platform
    rows = [_row("1", query_plan=plan, plan_fingerprint=plan.plan_fingerprint)]

    _, companion, _ = _export(tmp_path, platform, rows, (1, 0, []))

    assert companion["fields_not_printed"] == expected


def test_text_plan_entry_has_kind_text_and_no_version(tmp_path):
    text = "FILTER [(col(o_total)) > (10)]"
    plan = {"platform": "polars", "plan_type": "optimized", "plan_text": text, "optimization_hints": []}
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rows = [_row("1", query_plan=plan, plan_fingerprint=fingerprint)]

    primary, companion, _ = _export(tmp_path, "Polars", rows, (1, 0, []))

    check_plans(primary, companion)
    assert companion["fields_not_printed"] is None
    (entry,) = companion["queries"].values()
    assert entry["fingerprint_kind"] == "text"
    assert [name for name in ENTRY_FIELDS if name not in entry] == ["fingerprint_version"]


class _FailingEngine:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise RuntimeError("engine says no")

        return fail

    def cursor(self):
        return _FailingCursor()


class _FailingCursor(_FailingEngine):
    def close(self):
        pass


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("athena", "AthenaAdapter"),
        ("azure_synapse", "AzureSynapseAdapter"),
        ("bigquery", "BigQueryAdapter"),
        ("clickhouse.adapter", "ClickHouseAdapter"),
        ("databend.adapter", "DatabendAdapter"),
        ("databricks.adapter", "DatabricksAdapter"),
        ("datafusion", "DataFusionAdapter"),
        ("doris", "DorisAdapter"),
        ("duckdb", "DuckDBAdapter"),
        ("fabric_warehouse", "FabricWarehouseAdapter"),
        ("firebolt", "FireboltAdapter"),
        ("gizmosql", "GizmoSQLAdapter"),
        ("hardcharger", "HardchargerAdapter"),
        ("lakesail", "LakeSailAdapter"),
        ("motherduck", "MotherDuckAdapter"),
        ("postgresql", "PostgreSQLAdapter"),
        ("questdb", "QuestDBAdapter"),
        ("redshift", "RedshiftAdapter"),
        ("singlestore", "SingleStoreAdapter"),
        ("snowflake", "SnowflakeAdapter"),
        ("spark", "SparkAdapter"),
        ("sqlite", "SQLiteAdapter"),
        ("trino", "TrinoAdapter"),
        ("velox", "VeloxAdapter"),
    ],
)
def test_adapter_keeps_the_engine_error_when_explain_fails(module, name, monkeypatch):
    adapter_module = importlib.import_module(f"benchbox.platforms.{module}")
    if module == "bigquery":
        monkeypatch.setattr(adapter_module, "bigquery", MagicMock())
    adapter_class = getattr(adapter_module, name)
    adapter = adapter_class.__new__(adapter_class)
    adapter.logger = logging.getLogger(__name__)
    adapter.__dict__.update(
        analyze_plans=False,
        dry_run_mode=False,
        project_id=None,
        dataset_id=None,
        maximum_bytes_billed=None,
        _table_columns={},
        _redact=lambda text: text,
        _rows=lambda connection, sql: connection.execute(sql),
        bind_external_query=lambda query: query,
        _qualify_table_names=lambda query: query,
    )

    output, error = _run_explain(adapter.get_query_plan, _FailingEngine(), "SELECT 1")

    assert output is None
    assert error == "engine says no"
