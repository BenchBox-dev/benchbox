from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from _project.scripts.explorer_pipeline.transformer import _normalized_cost, _parse_bundle
from benchbox.cli.platform_hooks import PlatformHookRegistry
from benchbox.core.cost.calculator import CostCalculator
from benchbox.core.cost.integration import add_cost_estimation_to_results
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import load_result_file
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.databricks.dataframe_adapter import DatabricksDataFrameAdapter
from benchbox.platforms.firebolt import FireboltAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.validation.bundle import ValidationResult, _validate_normalized_cost_block

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.usefixtures("fresh_pricing")]

SECONDS = 60.0

WAREHOUSE_COLUMNS = ("name", "type", "size", "generation", "min_cluster_count", "max_cluster_count")


def _connection(answer):
    cursor = Mock()

    def execute(sql, *_args):
        rows = answer(sql)
        cursor.fetchone.return_value = rows[0] if rows else None
        cursor.fetchall.return_value = rows
        return cursor

    cursor.execute.side_effect = execute
    cursor.description = [(name,) for name in (*WAREHOUSE_COLUMNS, "enable_query_acceleration")]
    connection = Mock()
    connection.cursor.return_value = cursor
    return connection


def _snowflake(warehouses=None, acceleration="false"):
    rows = warehouses or [("WH", "STANDARD", "X-Small", "1", 1, 1, acceleration)]

    def answer(sql):
        if "SHOW WAREHOUSES" in sql:
            return rows
        if "CURRENT_REGION" in sql:
            return [("AWS_US_EAST_1",)]
        if "current_version" in sql:
            return [("9.0",)]
        return []

    adapter = SnowflakeAdapter(
        account="a", username="u", password="p", compute_resource="WH", database="DB", edition="standard"
    )
    return adapter, adapter.get_platform_info, _connection(answer)


def _firebolt(edition="standard"):
    answers = iter([[("3.0",)], [("engine", "M", "COMPUTE_OPTIMIZED", 2, "RUNNING", 1, 1)]])
    adapter = FireboltAdapter(
        account_name="acct",
        client_id="id",
        client_secret="secret",
        compute_resource="engine",
        database="DB",
        region="us-east-1",
        edition=edition,
    )
    return adapter, adapter.get_platform_info, _connection(lambda _sql: next(answers, []))


def _databricks(adapter_class=DatabricksAdapter, warehouse_type="PRO", serverless=True, tier="premium", **options):
    with patch("benchbox.platforms.databricks.adapter.databricks_sql"):
        adapter = adapter_class(
            server_hostname="dbc.cloud.databricks.com",
            http_path="/sql/1.0/warehouses/wh",
            access_token="token",
            region="us-east-1",
            tier=tier,
            **options,
        )
    warehouse = SimpleNamespace(
        id="wh",
        name="wh",
        cluster_size="2X-Small",
        warehouse_type=SimpleNamespace(value=warehouse_type),
        enable_serverless_compute=serverless,
        enable_photon=True,
        channel=None,
        min_num_clusters=1,
        max_num_clusters=1,
    )

    def platform_info(connection):
        workspace = Mock()
        workspace.warehouses.get.return_value = warehouse
        with patch.object(adapter, "_get_workspace_client", return_value=workspace):
            return adapter.get_platform_info(connection)

    return adapter, platform_info, _connection(lambda _sql: [("15.0",)])


PLATFORMS = {
    "snowflake": (_snowflake, 2.0 / 60),
    "databricks": (_databricks, 4 * 0.70 / 60),
    "firebolt": (_firebolt, 16 * 0.23 / 60),
}


def _rows(test_type, streams, status="SUCCESS", run=None):
    rows = []
    for stream in streams:
        row = {
            "query_id": "Q1",
            "execution_time_seconds": SECONDS,
            "status": status,
            "rows_returned": 1,
        }
        if status == "SUCCESS":
            row["resource_usage"] = {"execution_time_seconds": SECONDS}
        if test_type:
            row["test_type"] = test_type
        if stream is not None:
            row["stream_id"] = stream
        if run:
            row["run"] = run
        rows.append(row)
    return rows


def _throughput_result(rows):
    streams = [
        SimpleNamespace(
            stream_id=row["stream_id"],
            query_results=[
                {
                    "query_id": "Q1",
                    "execution_time_seconds": SECONDS,
                    "success": True,
                    "resource_usage": row.get("resource_usage"),
                }
            ],
            duration=SECONDS,
            start_time=0.0,
            end_time=SECONDS,
            success=True,
            queries_executed=1,
            queries_successful=1,
            queries_failed=0,
        )
        for row in rows
    ]
    return SimpleNamespace(
        stream_results=streams,
        total_time=SECONDS,
        start_time="",
        end_time=None,
        config=SimpleNamespace(num_streams=len(streams)),
        streams_executed=len(streams),
        streams_successful=len(streams),
        errors=[],
    )


def _firebolt_executed_rows(adapter, rows):
    for row in rows:
        if row["status"] != "SUCCESS":
            continue
        cursor = Mock()
        cursor.fetchall.return_value = [(1,)]
        connection = Mock()
        connection.cursor.return_value = cursor
        with patch("benchbox.platforms.firebolt.elapsed_seconds", return_value=SECONDS):
            executed = adapter.execute_query(connection, "SELECT 1", row["query_id"], validate_row_count=False)
        del row["resource_usage"]
        row.update(executed)


def _live_summary(platform_setup, mode, rows, *, second_power_run=False):
    adapter, get_platform_info, connection = platform_setup
    if isinstance(adapter, FireboltAdapter):
        _firebolt_executed_rows(adapter, rows)
    executions = adapter._create_standard_execution_phase(rows, "standard")
    throughput_rows = [row for row in rows if row.get("test_type") == "throughput"]
    adapter._last_throughput_test_result = _throughput_result(throughput_rows) if throughput_rows else None
    if any(row.get("test_type") == "maintenance" for row in rows):
        adapter._last_maintenance_test_result = {"total_time": SECONDS, "start_time": "", "end_time": ""}
    if second_power_run:
        adapter._second_power_test_result = object()
    power_fields = {"power_at_size": 0.0, "refresh_first_set": None, "refresh_functions": None, "timing": None}
    with patch.object(adapter, "_power_result_fields", side_effect=lambda *_args: dict(power_fields)):
        phases = adapter._build_execution_phases(rows, executions, {"test_execution_type": mode}, None)[0]
    info = get_platform_info(connection)
    result = TPCHBenchmark(scale_factor=0.01).create_enhanced_benchmark_result(
        platform=adapter.platform_name,
        query_results=rows,
        execution_metadata={},
        phases=phases,
        platform_info=info,
        **adapter._resolve_normalized_metadata(connection, info),
        test_execution_type=mode,
    )
    return add_cost_estimation_to_results(result).cost_summary


def _live_cost(platform_setup, mode, rows):
    return _live_summary(platform_setup, mode, rows)["normalized_cost"]


MODES = {
    "standard": lambda: _rows(None, [None, None]),
    "power": lambda: _rows("power", [None, None]),
    "throughput": lambda: _rows("throughput", [1, 2]),
    "combined": lambda: _rows("power", [None]) + _rows("throughput", [1, 2]),
}


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("mode", MODES)
def test_live_run_is_estimated_only_when_its_costed_queries_did_not_overlap(platform, mode) -> None:
    setup, price_per_query = PLATFORMS[platform]
    rows = MODES[mode]()

    cost = _live_cost(setup(), mode, rows)

    if mode in ("standard", "power"):
        assert cost["cost_status"] == "estimated", cost.get("unavailability_reasons")
        assert cost["normalized_cost_usd"] is None
        assert float(cost["estimated_cost_usd"]) == pytest.approx(len(rows) * price_per_query, abs=1e-6)
    else:
        assert cost["cost_status"] == "unavailable"
        assert cost["normalized_cost_usd"] is None
        assert any("overlap concurrent streams" in reason for reason in cost["unavailability_reasons"])


def _two_power_runs():
    return _rows("power", [None], run=1) + _rows("power", [None], run=2)


CHARGING = {
    **{mode: (mode, build) for mode, build in MODES.items()},
    "maintenance": ("maintenance", lambda: _rows("maintenance", [None, None])),
    "power-and-maintenance": ("power", lambda: _rows("power", [None]) + _rows("maintenance", [None])),
    "two-power-runs": ("power", _two_power_runs),
}


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("shape", CHARGING)
def test_live_run_charges_every_execution_exactly_once(platform, shape) -> None:
    setup, price_per_query = PLATFORMS[platform]
    mode, build = CHARGING[shape]
    rows = build()

    summary = _live_summary(setup(), mode, rows, second_power_run=shape == "two-power-runs")

    assert summary["total_cost"] == pytest.approx(len(rows) * price_per_query)
    reasons = summary["normalized_cost"].get("unavailability_reasons", [])
    assert not any("have no cost" in reason for reason in reasons)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize(
    "unpriced", [lambda: _rows("power", [None], status="FAILED"), lambda: _rows("power", [None], run=2)]
)
def test_live_run_with_an_uncosted_query_is_not_normalized(platform, unpriced) -> None:
    extra = unpriced()

    cost = _live_cost(PLATFORMS[platform][0](), "power", _rows("power", [None]) + extra)

    assert cost["cost_status"] == "unavailable"
    assert "normalized cost unavailable: 1 executed queries have no cost" in cost["unavailability_reasons"]


def test_live_databricks_dataframe_run_is_not_priced_from_the_sql_warehouse() -> None:
    with patch("benchbox.platforms.databricks.dataframe_adapter.DATABRICKS_CONNECT_AVAILABLE", True):
        setup = _databricks(DatabricksDataFrameAdapter, execution_mode="dataframe", compute_resource="cluster-1")

    cost = _live_cost(setup, "power", _rows("power", [None]))

    assert cost["cost_status"] == "unavailable"
    assert any("DataFrame runs use a cluster" in reason for reason in cost["unavailability_reasons"])


@pytest.mark.parametrize("warehouse_type", ["CLASSIC", "PRO"])
def test_live_databricks_run_with_separate_machine_charges_is_not_normalized(warehouse_type) -> None:
    cost = _live_cost(_databricks(warehouse_type=warehouse_type, serverless=False), "power", _rows("power", [None]))

    assert cost["cost_status"] == "unavailable"
    assert cost["normalized_cost_usd"] is None
    assert any("bills the machines" in reason for reason in cost["unavailability_reasons"])


def test_live_snowflake_run_with_query_acceleration_is_not_normalized() -> None:
    cost = _live_cost(_snowflake(acceleration="true"), "power", _rows("power", [None]))

    assert cost["cost_status"] == "unavailable"
    assert any("query acceleration" in reason for reason in cost["unavailability_reasons"])


def test_live_snowflake_sizing_comes_from_the_warehouse_with_the_exact_name() -> None:
    warehouses = [
        ("WHX", "STANDARD", "X-Large", "1", 4, 4, "false"),
        ("WH", "STANDARD", "X-Small", "1", 1, 1, "false"),
    ]

    cost = _live_cost(_snowflake(warehouses), "power", _rows("power", [None]))

    assert float(cost["estimated_cost_usd"]) == pytest.approx(2.0 / 60, abs=1e-6)


def test_reexporting_a_reloaded_result_keeps_its_recorded_cost(tmp_path) -> None:
    adapter, get_platform_info, connection = _snowflake()
    rows = _rows("power", [None])
    executions = adapter._create_standard_execution_phase(rows, "standard")
    phases = adapter._build_execution_phases(rows, executions, {"test_execution_type": "power"}, None)[0]
    info = get_platform_info(connection)
    result = TPCHBenchmark(scale_factor=0.01).create_enhanced_benchmark_result(
        platform=adapter.platform_name,
        query_results=rows,
        execution_metadata={},
        phases=phases,
        platform_info=info,
        **adapter._resolve_normalized_metadata(connection, info),
        test_execution_type="power",
    )
    first = ResultExporter(output_dir=tmp_path / "first").export_result(result, ["json"])["json"]

    reloaded = load_result_file(first)[0]
    second = ResultExporter(output_dir=tmp_path / "second").export_result(reloaded, ["json"])["json"]

    recorded = json.loads(first.read_text(encoding="utf-8"))["normalized_cost"]
    assert recorded["cost_status"] == "estimated"
    assert json.loads(second.read_text(encoding="utf-8"))["normalized_cost"] == recorded
    validation = ValidationResult(str(second))
    _validate_normalized_cost_block(recorded, validation)
    assert validation.errors == []
    published = _normalized_cost(_parse_bundle(json.loads(second.read_text(encoding="utf-8"))))
    assert published.to_dict() == recorded


@pytest.mark.parametrize(
    "refresh",
    [
        ("_last_power_test_result", "power"),
        ("_last_throughput_test_result", "throughput"),
    ],
    ids=["power-refresh-functions", "throughput-refresh-stream"],
)
def test_live_run_with_uncosted_refresh_functions_is_not_normalized(refresh) -> None:
    mode = refresh[1]
    adapter, get_platform_info, connection = _snowflake()
    rows = _rows(mode, [1])
    executions = adapter._create_standard_execution_phase(rows, "standard")
    if mode == "power":
        adapter._last_power_test_result = SimpleNamespace(
            refresh_functions=[{"function": "RF1", "duration": SECONDS, "success": True}],
            config=SimpleNamespace(refresh_first_set=1),
        )
    else:
        adapter._last_throughput_test_result = _throughput_result(rows)
        adapter._last_throughput_test_result.refresh_stream = {"success": True, "functions": ["RF1"]}
    with patch.object(
        adapter,
        "_power_result_fields",
        return_value={"power_at_size": 0.0, "refresh_first_set": 1, "refresh_functions": ["RF1"], "timing": None},
    ):
        phases = adapter._build_execution_phases(rows, executions, {"test_execution_type": mode}, None)[0]
    info = get_platform_info(connection)
    result = TPCHBenchmark(scale_factor=0.01).create_enhanced_benchmark_result(
        platform=adapter.platform_name,
        query_results=rows,
        execution_metadata={},
        phases=phases,
        platform_info=info,
        **adapter._resolve_normalized_metadata(connection, info),
        test_execution_type=mode,
    )

    cost = add_cost_estimation_to_results(result).cost_summary["normalized_cost"]

    assert cost["cost_status"] == "unavailable"
    assert "normalized cost unavailable: refresh functions ran and are not costed" in cost["unavailability_reasons"]


@pytest.mark.parametrize(
    ("configured", "expected"), [("WH", 2.0), ('"wh"', 16.0), ("wh", 2.0)], ids=["upper", "quoted", "unquoted-lower"]
)
def test_live_snowflake_warehouse_name_resolves_as_snowflake_does(configured, expected) -> None:
    warehouses = [
        ("wh", "STANDARD", "Large", "1", 1, 1, "false"),
        ("WH", "STANDARD", "X-Small", "1", 1, 1, "false"),
    ]
    adapter, get_platform_info, connection = _snowflake(warehouses)
    adapter.warehouse = configured

    info = get_platform_info(connection)

    assert info["compute_configuration"]["warehouse_size"] == ("Large" if expected == 16.0 else "X-Small")


def test_reexport_without_a_normalized_verdict_recalculates(tmp_path) -> None:
    result = TPCHBenchmark(scale_factor=0.01).create_enhanced_benchmark_result(
        platform="Snowflake", query_results=[], execution_metadata={}
    )
    result.cost_summary = {"total_cost": 123.0}

    exported = ResultExporter(output_dir=tmp_path).export_result(result, ["json"])["json"]

    assert load_result_file(exported)[0].cost_summary.get("total_cost") != 123.0


@pytest.mark.parametrize(
    ("platform", "pairs", "price_per_query"),
    [
        ("snowflake", [("edition", "enterprise")], 3.0 / 60),
        ("databricks", [("tier", "enterprise")], 4 * 0.70 / 60),
        ("firebolt", [("edition", "enterprise")], 16 * 0.35 / 60),
    ],
)
def test_parsed_platform_option_reaches_the_estimate(platform, pairs, price_per_query) -> None:
    parsed = PlatformHookRegistry.parse_options(platform, pairs)
    options = {key: parsed[key] for key, _value in pairs}
    if platform == "snowflake":
        adapter = SnowflakeAdapter.from_config(
            {"account": "a", "username": "u", "password": "p", "benchmark": "tpch", "scale_factor": 1.0, **options}
            | {"compute_resource": "WH", "database": "DB"}
        )
        _, _, connection = _snowflake()
        setup = (adapter, adapter.get_platform_info, connection)
    elif platform == "databricks":
        setup = _databricks(**options)
    else:
        setup = _firebolt(**options)

    cost = _live_cost(setup, "power", _rows("power", [None]))

    assert cost["cost_status"] == "estimated", cost.get("unavailability_reasons")
    assert float(cost["estimated_cost_usd"]) == pytest.approx(price_per_query, abs=1e-6)


@pytest.mark.parametrize("platform", ["redshift", "synapse"])
def test_dedicated_compute_priced_from_run_time_is_estimated(platform) -> None:
    config = {
        "redshift": {"cloud": "aws", "region": "us-east-1", "node_type": "ra3.xlplus", "node_count": 2},
        "synapse": {"cloud": "azure", "region": "eastus", "mode": "dedicated", "dwu_level": "dw100c"},
    }[platform]
    calculator = CostCalculator()
    query_cost = calculator.calculate_query_cost(platform, {"execution_time_seconds": SECONDS}, config)
    benchmark_cost = calculator.calculate_benchmark_cost(
        [calculator.calculate_phase_cost("power_test", [query_cost])], {"platform": platform}
    )

    cost, warnings = calculator.calculate_normalized_benchmark_cost(platform, benchmark_cost, config)

    assert cost.cost_status == "estimated", warnings
    assert cost.normalized_cost_usd is None
    assert float(cost.estimated_cost_usd) == pytest.approx(query_cost.compute_cost, abs=1e-6)
