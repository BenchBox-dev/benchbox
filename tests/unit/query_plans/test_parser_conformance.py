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

from benchbox.core.dataframe.profiling import QueryPlan
from benchbox.core.execution_engine import unmeasured_statements
from benchbox.core.query_plans.comparison import compare_query_plans
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform, get_parser_registry
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.schema import build_plans_payload
from benchbox.platforms.base.adapter import PlatformAdapter
from benchbox.platforms.base.result_capture import _run_explain
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from scripts.verify_seed_intake import Refusal, check_plans

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CASE_ROOT = Path(__file__).with_name("parser_conformance")

CAPTURED = CASE_ROOT.parents[2] / "fixtures" / "query_plans"
RECORDED_SHAPES = {
    "clickhouse-local": "clickhouse_chdb",
    "clickhouse-server": "clickhouse",
    "databend": "databend",
    "doris": "doris",
    "lakesail": "lakesail",
    "presto": "presto",
    "singlestore": "singlestore",
    "spark": "spark",
    "trino": "trino",
}
UNVERIFIED_PARSERS = {
    "AzureSynapseQueryPlanParser",
    "BigQueryQueryPlanParser",
    "FabricWarehouseQueryPlanParser",
    "FireboltQueryPlanParser",
    "RedshiftQueryPlanParser",
    "SnowflakeQueryPlanParser",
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


def _field_matches(name: str, actual: list, expected: list) -> bool:
    if name in ("table", "join_type"):
        return sorted(actual) == sorted(expected)
    if name == "limit":
        return set(actual) == set(expected)
    if name == "sort_keys":
        return [direction for _, direction in actual] == [direction for _, direction in expected] and all(
            want in got for (got, _), (want, _) in zip(actual, expected)
        )
    return all(any(want in got for got in actual) for want in expected) and all(
        any(want in got for want in expected) for got in actual
    )


def _field_is_right(engine: str, shape: str, field: str, actual: list) -> bool:
    case = CASES[engine]
    expected = case["shapes"][shape]["expect"].get(field, [])
    markers = case["not_printed"].get(field)
    if markers is None:
        return _field_matches(field, actual, expected)
    printed_here = shape in case.get("printed_in", {}).get(field, ())
    if any(re.search(marker, _raw(engine, shape), re.IGNORECASE) for marker in markers) != printed_here:
        return False
    return _field_matches(field, actual, expected) if printed_here else actual == []


def _known_gaps(engine: str, *, changes: bool) -> set[str]:
    return {gap for gap in CASES[engine]["known_gaps"] if gap.startswith("change.") == changes}


def test_every_registered_parser_has_real_output_or_is_listed_unverified():
    registry = get_parser_registry()
    registered = {
        name for platform in registry.get_all_platforms() for _, name in registry.get_parser_versions(platform)
    }
    covered = {case["parser"] for case in CASES.values()}
    covered.update(type(get_parser_for_platform(name)).__name__ for name in (*RECORDED_SHAPES, "polars"))

    assert covered.isdisjoint(UNVERIFIED_PARSERS)
    assert registered == covered | UNVERIFIED_PARSERS


@pytest.mark.parametrize("engine", sorted(CASES))
def test_case_is_complete(engine):
    case = CASES[engine]
    checks = {f"{shape}.{field}" for shape in case["shapes"] for field in FIELDS}
    checks |= {f"change.{name}" for name in CHANGES}

    assert type(get_parser_for_platform(case["platform"])).__name__ == case["parser"]
    assert case["engine_version"] and case["source"]
    assert set(SHAPES) <= set(case["shapes"])
    assert set(case["not_printed"]) <= set(FIELDS)
    assert set(case.get("printed_in", {})) <= set(case["not_printed"])
    assert all(set(shapes) <= set(case["shapes"]) for shapes in case.get("printed_in", {}).values())
    assert set(case["known_gaps"]) <= checks


@pytest.mark.parametrize("engine", sorted(CASES))
def test_parser_declares_the_fields_its_engine_does_not_print(engine):
    parser = get_parser_for_platform(CASES[engine]["platform"])

    assert set(parser.FIELDS_NOT_PRINTED) == set(CASES[engine]["not_printed"])


@pytest.mark.parametrize("engine", sorted(CASES))
def test_fields_match_engine_output(engine):
    wrong = {}
    for shape in CASES[engine]["shapes"]:
        fields = _fields(_parse(engine, shape))
        wrong |= {
            f"{shape}.{field}": fields[field]
            for field in FIELDS
            if not _field_is_right(engine, shape, field, fields[field])
        }

    assert wrong.keys() == _known_gaps(engine, changes=False), wrong


@pytest.mark.parametrize("engine", sorted(CASES))
def test_changing_the_query_changes_the_fingerprint(engine):
    unnoticed = {
        f"change.{change}"
        for change, (field, before, after) in CHANGES.items()
        if field not in CASES[engine]["not_printed"]
        and _parse(engine, before).plan_fingerprint == _parse(engine, after).plan_fingerprint
    }

    assert unnoticed == _known_gaps(engine, changes=True)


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


def _export(
    directory: Path, platform: str, rows: list[dict], stats: tuple, mode: str = "sql"
) -> tuple[dict, dict, BenchmarkResults]:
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
        platform_info={"execution_mode": mode},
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


ENGINE_ROUTES = {
    "clickhouse-local": ("clickhouse_local.ClickHouseLocalAdapter", "clickhouse-local", "clickhouse-server"),
    "clickhouse-server": ("clickhouse_server.ClickHouseServerAdapter", "clickhouse-server", "clickhouse-local"),
    "clickhouse-cloud": ("clickhouse_cloud.ClickHouseCloudAdapter", "clickhouse-server", "clickhouse-server"),
    "clickhouse-deployment-local": ("clickhouse.adapter.ClickHouseAdapter", "clickhouse-local", "clickhouse-server"),
    "databend": ("databend.adapter.DatabendAdapter", "databend", "snowflake"),
    "doris": ("doris.DorisAdapter", "doris", "starrocks"),
    "lakesail": ("lakesail.LakeSailAdapter", "lakesail", "spark"),
    "lakesail-df": ("dataframe.lakesail_df.LakeSailDataFrameAdapter", "lakesail", "pyspark"),
    "spark": ("spark.SparkAdapter", "spark", "databricks"),
    "pyspark": ("pyspark.sql_adapter.PySparkSQLAdapter", "spark", "spark"),
    "pyspark-df": ("dataframe.pyspark_df.PySparkDataFrameAdapter", "spark", "lakesail"),
    "databricks": ("databricks.adapter.DatabricksAdapter", "spark", "spark"),
    "velox": ("velox.VeloxAdapter", "spark", "spark"),
    "presto": ("presto.PrestoAdapter", "presto", "trino"),
    "trino": ("trino.TrinoAdapter", "trino", "presto"),
    "athena": ("athena.AthenaAdapter", "trino", "trino"),
    "starburst": ("starburst.StarburstAdapter", "trino", "trino"),
    "singlestore": ("singlestore.SingleStoreAdapter", "singlestore", "doris"),
    "motherduck": ("motherduck.MotherDuckAdapter", "duckdb", "duckdb"),
    "gizmosql": ("gizmosql.GizmoSQLAdapter", "duckdb", "duckdb"),
    "hardcharger": ("hardcharger.HardchargerAdapter", "duckdb", "duckdb"),
    "ducklake": ("ducklake.DuckLakeAdapter", "duckdb", "duckdb"),
    "cedardb": ("cedardb.CedarDBAdapter", "cedardb", "postgresql"),
    "citus": ("citus.CitusAdapter", "postgresql", "postgresql"),
    "timescaledb": ("timescaledb.TimescaleDBAdapter", "postgresql", "postgresql"),
    "paradedb": ("paradedb.ParadeDBAdapter", "postgresql", "postgresql"),
    "pg-duckdb": ("pg_duckdb.PgDuckDBAdapter", "postgresql", "postgresql"),
    "pg-mooncake": ("pg_mooncake.PgMooncakeAdapter", "postgresql", "postgresql"),
    "fabric-warehouse": ("fabric_warehouse.FabricWarehouseAdapter", "fabric_warehouse", "synapse"),
    "synapse": ("azure_synapse.AzureSynapseAdapter", "azure_synapse", "fabric-warehouse"),
    "datafusion-df": ("dataframe.datafusion_df.DataFusionDataFrameAdapter", "datafusion", "duckdb"),
    "polars-df": ("dataframe.polars_df.PolarsDataFrameAdapter", "polars", "datafusion"),
}
DECLARED_FIELDS = {
    "cedardb": [],
    "datafusion-df": [],
    "doris": ["aggregates", "group_keys", "limit", "sort_keys"],
}
SAMPLES = {
    "azure_synapse": "azure_synapse_explain_sample.xml",
    "fabric_warehouse": "fabric_warehouse_showplan_sample.txt",
}


def _engine_texts(source: str) -> list[str]:
    if source == "polars":
        import polars as pl

        frame = pl.LazyFrame({"v": [1, 2, 3]})
        return [frame.filter(pl.col("v") > bound).explain() for bound in (1, 2)]
    if source in RECORDED_SHAPES:
        stem = RECORDED_SHAPES[source]
        extension = "json" if source in {"trino", "presto"} else "txt"
        return [
            (CAPTURED / f"{stem}_captured_{shape}.{extension}").read_text(encoding="utf-8")
            for shape in ("scan_filter", "join", "aggregate", "union")
        ]
    if source in SAMPLES:
        return [(CAPTURED / SAMPLES[source]).read_text(encoding="utf-8")]
    return [_raw(source, shape) for shape in ("filter", "inner", "group_two_aggregates", "union")]


def _adapter(dotted: str):
    module, name = dotted.rsplit(".", 1)
    adapter_class = getattr(importlib.import_module(f"benchbox.platforms.{module}"), name)
    adapter = adapter_class.__new__(adapter_class)
    adapter.logger = logging.getLogger(__name__)
    adapter.query_plans_captured = 0
    adapter.deployment_mode = "local"
    return adapter


@pytest.mark.parametrize("route", ENGINE_ROUTES)
def test_additional_engine_plans_survive_public_export_and_comparison(route, tmp_path):
    dotted, source, sibling = ENGINE_ROUTES[route]
    adapter = _adapter(dotted)
    mode = "dataframe" if route.endswith("-df") else "sql"
    plans = []
    for number, text in enumerate(_engine_texts(source), 1):
        if mode == "dataframe":
            captured = QueryPlan(platform=source, plan_type="logical", plan_text=text)
            plan = adapter._structure_dataframe_plan(captured, str(number))
            plan.raw_explain_output = None
        else:
            plan, _ = adapter._parse_captured_plan(str(number), text, 0.0)
        plans.append(plan)
    rows = [_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint) for plan in plans]
    primary, companion, loaded = _export(tmp_path, adapter.platform_name, rows, (len(rows), 0, []), mode=mode)

    check_plans(primary, companion)
    assert companion["fields_not_printed"] == DECLARED_FIELDS.get(route)
    restored = {row["query_id"]: row["query_plan"] for row in loaded.query_results}
    for plan in plans:
        saved = restored[plan.query_id]
        assert saved.platform == plan.platform
        assert saved.raw_explain_output is None
        assert _fields(saved) == _fields(plan)
        comparison = compare_query_plans(plan, saved)
        if source in {"clickhouse-local", "clickhouse-server", "azure_synapse"}:
            assert not comparison.comparable and not comparison.plans_identical
            reason = "Synapse distributed operations" if source == "azure_synapse" else "actions=1"
            assert reason in comparison.summary
        else:
            assert comparison.fingerprints_match
    if len(plans) > 1:
        assert not compare_query_plans(restored["1"], restored["2"]).plans_identical

    next(iter(companion["queries"].values()))["plan"]["platform"] = sibling
    with pytest.raises(Refusal, match="no matching logical plan"):
        check_plans(primary, companion)


@pytest.mark.parametrize("route", ["pg-mooncake", "pg-duckdb"])
def test_duckdbscan_preserves_the_embedded_plan_across_public_reload(route, tmp_path):
    adapter = _adapter(ENGINE_ROUTES[route][0])
    rows = []
    for i, (table, predicate, profile) in enumerate(
        [("items", "v>1", False), ("items", "v>1", True), ("items", "v>2", False), ("other", "v>1", False)], 1
    ):
        fields = {"Table": table, "Filters": predicate, "Projections": ["v", "k"]}
        scan = {"name": "MOONCAKE_SCAN " if route == "pg-mooncake" else "SEQ_SCAN", "extra_info": fields}
        nested = [scan]
        if profile:
            scan["operator_name"] = scan.pop("name")
            scan["operator_rows_scanned"] = 20
            nested = {
                "query_name": "private synthetic SQL",
                "latency": 0.1,
                "children": [{"operator_name": "EXPLAIN_ANALYZE", "children": [scan]}],
            }
        wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": nested}
        plan, _ = adapter._parse_captured_plan(str(i), json.dumps([{"Plan": wrapper}]), 0.0)
        rows.append(_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint))

    primary, companion, loaded = _export(tmp_path, adapter.platform_name, rows, (4, 0, []))
    check_plans(primary, companion)
    assert "private synthetic SQL" not in json.dumps(companion)
    first, profile, filtered, renamed = (row["query_plan"] for row in loaded.query_results)
    assert profile.platform == route
    (child,) = profile.logical_root.children
    assert child.table_name == "items"
    assert child.filter_expressions == ["v>1"]
    assert child.projection_expressions == ["v", "k"]
    assert child.physical_operator.properties["rows_scanned"] == 20
    assert compare_query_plans(first, profile).plans_identical
    for change in (filtered, renamed):
        assert change.plan_fingerprint != first.plan_fingerprint
        comparison = compare_query_plans(first, change)
        assert comparison.comparable and not comparison.plans_identical


@pytest.mark.parametrize(
    ("shape", "printed", "expressions"),
    [
        ("join", ["c_name[#13]", "o_total[#11]"], ["c_name#3", "o_total#3"]),
        ("window", ["o_id[#3]", "running[#6]"], ["o_id#2", "running#1"]),
    ],
)
def test_doris_verbose_projection_order_survives_public_export_and_comparison(tmp_path, shape, printed, expressions):
    adapter = _adapter(ENGINE_ROUTES["doris"][0])
    text = (CAPTURED / f"doris_verbose_captured_{shape}.txt").read_text(encoding="utf-8")
    changed = text.replace(
        f"final projections: {', '.join(printed)}", f"final projections: {', '.join(reversed(printed))}"
    )
    rows = []
    for query_id, output in enumerate((text, text, changed), 1):
        plan, _ = adapter._parse_captured_plan(str(query_id), output, 0.0)
        rows.append(_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint))

    primary, companion, loaded = _export(tmp_path, adapter.platform_name, rows, (3, 0, []))
    check_plans(primary, companion)
    first, repeat, reordered = (row["query_plan"] for row in loaded.query_results)
    assert first.logical_root.projection_expressions == expressions
    assert reordered.logical_root.projection_expressions == expressions[::-1]
    assert compare_query_plans(first, repeat).plans_identical
    assert first.plan_fingerprint != reordered.plan_fingerprint
    comparison = compare_query_plans(first, reordered)
    assert not comparison.plans_identical
    assert comparison.operator_diffs[0].differences["projection_expressions"] == {
        "left": expressions,
        "right": expressions[::-1],
    }


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("postgres", ["limit"]), ("postgresql", ["limit"]), ("duckdb", []), ("motherduck", None), ("gizmosql", None)],
)
def test_parser_reuse_does_not_declare_fields_for_another_engine(platform, expected, tmp_path):
    plan = _parse("duckdb", "filter")
    plan.platform = platform
    rows = [_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint)]

    _, companion, _ = _export(tmp_path, platform, rows, (1, 0, []))

    assert companion["fields_not_printed"] == expected


@pytest.mark.parametrize(
    ("mode", "platform", "accepted"),
    [
        ("sql", "lakesail", True),
        ("sql", "lakesail-sql", True),
        ("sql", "lakesail-df", False),
        ("dataframe", "lakesail", True),
        ("dataframe", "lakesail-df", True),
        ("dataframe", "lakesail-sql", False),
    ],
)
def test_plan_platform_naming_a_mode_must_match_the_run_mode(mode, platform, accepted, tmp_path):
    plan = _parse("duckdb", "filter")
    plan.platform = platform
    rows = [_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint)]
    primary, companion, _ = _export(tmp_path, "LakeSail", rows, (1, 0, []), mode=mode)

    if accepted:
        check_plans(primary, companion)
    else:
        with pytest.raises(Refusal, match="no matching logical plan"):
            check_plans(primary, companion)


def test_firebolt_sort_order_survives_public_intake(tmp_path):
    parser = get_parser_for_platform("firebolt")
    rows = []
    for placement in ("First", "Last"):
        text = f'[0] [Sort] OrderBy: [v Descending {placement}]\n \\_[1] [StoredTable] Name: "orders"'
        plan = parser.parse_explain_output(placement, text)
        rows.append(_row(placement, query_plan=plan, plan_fingerprint=plan.plan_fingerprint))
    primary, companion, loaded = _export(tmp_path, "Firebolt", rows, (2, 0, []))

    check_plans(primary, companion)
    first, last = [row["query_plan"] for row in loaded.query_results]
    assert first.logical_root.sort_keys == [{"expr": "v NULLS FIRST", "direction": "DESC"}]
    assert last.logical_root.sort_keys == [{"expr": "v NULLS LAST", "direction": "DESC"}]
    assert not compare_query_plans(first, last).plans_identical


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


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def _with_other_generated_names(text: str) -> str:
    def rename(value):
        if isinstance(value, list):
            return [rename(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: f"renamed_{item}"
            if key in ("iu", "originalIU", "tid", "tableoid", "rowstate") and isinstance(item, str)
            else rename(item)
            for key, item in value.items()
        }

    return json.dumps(rename(json.loads(text)))


def _assert_cedardb_change_is_reported(recorded: str, changed: str) -> None:
    assert changed != recorded
    parser = get_parser_for_platform("cedardb")
    before, after, renamed, renamed_after = (
        parser.parse_explain_output("q", text)
        for text in (recorded, changed, _with_other_generated_names(recorded), _with_other_generated_names(changed))
    )

    assert before.plan_fingerprint != after.plan_fingerprint
    assert before.normalized_fingerprint != after.normalized_fingerprint
    assert before.plan_fingerprint == renamed.plan_fingerprint
    assert after.plan_fingerprint == renamed_after.plan_fingerprint
    assert not compare_query_plans(before, after).plans_identical


def test_cedardb_union_column_change_derived_from_recorded_plan_is_reported():
    recorded = (CASE_ROOT / "cedardb" / "union.txt").read_text(encoding="utf-8")
    changed = recorded.replace(
        '"columns":[{"expression":"iuref", "iu":"c_id"}]', '"columns":[{"expression":"iuref", "iu":"c_region"}]'
    )

    _assert_cedardb_change_is_reported(recorded, changed)


def test_cedardb_swapped_union_outputs_with_one_first_input_derived_from_recorded_plan_are_reported():
    plan = json.loads((CASE_ROOT / "cedardb" / "union.txt").read_text(encoding="utf-8"))
    union = plan["plan"]["input"]
    first, second = union["arguments"]
    first["columns"] *= 2
    second["columns"].append({"expression": "iuref", "iu": "c_region"})
    union["columns"].append({"iu": "second_output", "collate": ""})
    plan["plan"]["output"].append({"name": "other", "value": {"expression": "iuref", "iu": "second_output"}})
    recorded = json.dumps(plan)
    plan["plan"]["output"].reverse()

    _assert_cedardb_change_is_reported(recorded, json.dumps(plan))


@pytest.mark.parametrize(
    ("capture", "used", "other_read"),
    [
        ("tpch11", "ps_supplycost31", "ps_supplycost27"),
        ("tpcds41", "i_manufact27", "i_manufact26"),
    ],
)
def test_cedardb_use_of_another_shared_read_derived_from_recorded_plan_is_reported(capture, used, other_read):
    recorded = (CAPTURED / f"cedardb_captured_{capture}.txt").read_text(encoding="utf-8")
    changed = re.sub(rf'("expression":\s*"iuref",\s*"iu":\s*)"{used}"', rf'\1"{other_read}"', recorded)

    _assert_cedardb_change_is_reported(recorded, changed)


def test_cedardb_string_literals_are_normalized_in_filters_and_lists():
    raw = (CAPTURED / "cedardb_captured_tpcds41.txt").read_text(encoding="utf-8")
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
def test_public_capture_saves_plans_and_withholds_engine_diagnostics(engine, after_measurement, tmp_path):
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
    assert "absent_table" not in json.dumps(companion)
    assert error["error"] == "Plan capture failed; details withheld."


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
    assert error["error"] == "Plan capture failed; details withheld."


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
    rows = [_row(plan.query_id, query_plan=plan, plan_fingerprint=plan.plan_fingerprint)]

    _, companion, _ = _export(tmp_path, platform, rows, (1, 0, []))

    assert companion["fields_not_printed"] == expected


def test_plan_safety_uses_the_public_root_and_structured_credential_checks(monkeypatch):
    from benchbox.core.results.anonymization import public_plans_payload
    from benchbox.validation.bundle import unanonymized_plans_findings

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/srv/example-home")))
    source = {
        "queries": {
            query_id: {"plan": {"logical_root": {"projection_expressions": [field]}}}
            for query_id, field in [("1", "/srv/other-service/run"), ("2", "Bearer synthetic-test"), ("3", "k")]
        },
        "plans_captured": 3,
    }
    assert any("credential" in message for message in unanonymized_plans_findings(source))
    public = public_plans_payload(source, roots=["/srv"])
    assert list(public["queries"]) == ["3"]
    assert public["capture_failures"] == 2
    assert [error["reason"] for error in public["errors"]] == ["private_path_withheld", "credential_withheld"]
    assert not unanonymized_plans_findings(public)


@pytest.mark.parametrize(
    ("platform", "payload"),
    [
        ("bigquery", [{"id": 0, "steps": [{"kind": "READ", "substeps": ["FROM t", "WHERE equal($1, 'PATH')"]}]}]),
        ("snowflake", {"Operations": [[{"id": 0, "operation": "Result", "expressions": ["'PATH'"]}]]}),
    ],
)
@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/Users/synthetic-user/private/file.csv", "private_path_withheld"),
        ("Bearer synthetic-credential", "credential_withheld"),
        ("https://fake:password@example.invalid/plan", "credential_withheld"),
    ],
)
def test_public_export_withholds_private_expressions_without_rewriting_fingerprints(
    platform, payload, tmp_path, path, reason
):
    parser = get_parser_for_platform(platform)
    text = json.dumps(payload)
    private = parser.parse_explain_output("1", text.replace("PATH", path))
    public = parser.parse_explain_output("2", text.replace("PATH", "safe"))
    rows = [_row(p.query_id, query_plan=p, plan_fingerprint=p.plan_fingerprint) for p in (private, public)]

    primary, companion, loaded = _export(tmp_path, platform, rows, (2, 0, []))

    check_plans(primary, companion)
    assert path not in json.dumps([primary, companion])
    assert path in private.logical_root.get_structural_signature()
    assert (companion["plans_captured"], companion["capture_failures"]) == (1, 1)
    (failure,) = loaded.plan_capture_errors
    assert (failure["query_id"], failure["reason"]) == ("1", reason)
    first, second = loaded.query_results
    assert not first.get("query_plan")
    assert second["query_plan"].plan_fingerprint == public.plan_fingerprint


def test_public_text_plan_is_withheld_and_failure_survives_reload(tmp_path):
    text = "FILTER [(col(o_total)) > (10)]"
    plan = {"platform": "polars", "plan_type": "optimized", "plan_text": text, "optimization_hints": []}
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rows = [_row("1", query_plan=plan, plan_fingerprint=fingerprint)]

    primary, companion, loaded = _export(tmp_path, "Polars", rows, (1, 0, []))

    check_plans(primary, companion)
    assert companion["queries"] == {}
    assert text not in json.dumps(companion)
    assert fingerprint not in json.dumps(companion)
    assert loaded.plan_capture_errors[0]["reason"] == "raw_plan_withheld"
    assert loaded.plan_capture_errors[0]["query_id"] == "1"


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
        _decimal_columns=frozenset(),
        _redact=lambda text: text,
        _rows=lambda connection, sql: connection.execute(sql),
        bind_external_query=lambda query: query,
        _qualify_table_names=lambda query: query,
    )

    output, error = _run_explain(adapter.get_query_plan, _FailingEngine(), "SELECT 1")

    assert output is None
    assert error == "engine says no"
