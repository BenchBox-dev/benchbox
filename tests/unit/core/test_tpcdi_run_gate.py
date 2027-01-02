from __future__ import annotations

import functools
import json
from types import SimpleNamespace

import anyio
import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.benchmark_registry import get_all_benchmarks
from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.results.comparison_identity import platform_key
from benchbox.core.run_service import RunRefusedError, execute_run, refuse_unsupported_run
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.platform_profile import admitted_keys
from benchbox.core.tpcdi.run_gate import tpcdi_refusal, tpcdi_runtime, tpcdi_target
from benchbox.core.tuning.applied_ledger import HARNESS_DEFAULT, PHASE_SESSION, AppliedTuningLedger
from benchbox.mcp.jobs import DurableJobWorker, register_durable_job_tools
from benchbox.platforms import get_platform_adapter
from tests.unit.mcp.public_api import get_tool_functions

pytestmark = [pytest.mark.unit, pytest.mark.medium]

PLATFORM_REFUSAL = (
    "TPC-DI is unavailable while BenchBox reworks it to run the specification's workload "
    "(historical load, two incremental updates, automated audit). Earlier BenchBox TPC-DI results were withdrawn."
)
PHASES_REFUSAL = "TPC-DI supports only the generate, load and power phases."
ITERATIONS_REFUSAL = "TPC-DI runs once per invocation. --iterations above 1 and warm-up runs are not supported."
REGISTRY_DESCRIPTION = (
    "TPC-DI data integration benchmark: historical load, two incremental updates and the automated audit, "
    "on native generator data; scales 0.01, 0.1 and 1 are deterministic downsamples of scale factor 3."
)
TPCDI_RUN = ["run", "--benchmark", "tpcdi", "--platform", "duckdb", "--scale", "3"]


def _config() -> BenchmarkConfig:
    return BenchmarkConfig(name="tpcdi", display_name="TPC-DI", scale_factor=3)


class TestGate:
    @pytest.mark.parametrize("platform", ["duckdb", "DuckDB", " duckdb "])
    def test_duckdb_is_accepted(self, platform: str) -> None:
        assert tpcdi_refusal(platform=platform, phases="generate,load,power") is None

    @pytest.mark.parametrize(("platform", "mode"), admitted_keys())
    def test_every_admitted_platform_is_accepted(self, platform: str, mode: str) -> None:
        assert tpcdi_refusal(platform=platform, phases="generate,load,power", mode=mode) is None

    def test_a_deployment_suffix_is_read_as_the_same_platform(self) -> None:
        assert tpcdi_refusal(platform="databend:self-hosted", phases="generate,load,power") is None

    @pytest.mark.parametrize("platform", ["motherduck", "sqlite", "snowflake", "modin-df"])
    def test_every_other_platform_is_refused(self, platform: str) -> None:
        assert tpcdi_refusal(platform=platform) == PLATFORM_REFUSAL

    @pytest.mark.parametrize(
        ("platform", "mode"), [("polars-df", None), ("polars", None), ("polars", "dataframe"), ("POLARS-DF", None)]
    )
    def test_polars_is_admitted_in_dataframe_mode_only(self, platform: str, mode: str | None) -> None:
        assert tpcdi_refusal(platform=platform, mode=mode) is None

    @pytest.mark.parametrize(
        ("platform", "mode", "attempted", "supported", "selector"),
        [
            ("polars", "sql", "SQL", "DataFrame", "polars-df"),
            ("pandas", "sql", "SQL", "DataFrame", "pandas-df"),
            ("dask", "sql", "SQL", "DataFrame", "dask-df"),
            ("lakesail", "sql", "SQL", "DataFrame", "lakesail-df"),
            ("duckdb", "dataframe", "DataFrame", "SQL", "duckdb"),
        ],
    )
    def test_a_platform_is_refused_naming_the_mode_it_is_admitted_for(
        self, platform: str, mode: str | None, attempted: str, supported: str, selector: str
    ) -> None:
        message = tpcdi_refusal(platform=platform, mode=mode)
        assert message is not None and message != PLATFORM_REFUSAL
        assert f"supported in {supported} mode only" in message
        assert f"{attempted} mode is not supported" in message
        assert f"--platform {selector})" in message

    def test_an_unknown_mode_is_named_as_given(self) -> None:
        message = tpcdi_refusal(platform="duckdb", mode="vectorized")
        assert message is not None and "vectorized mode is not supported" in message

    @pytest.mark.parametrize(("platform", "mode"), [("sqlite", "dataframe"), ("bigquery", None)])
    def test_an_unadmitted_platform_keeps_the_general_refusal_in_any_mode(
        self, platform: str, mode: str | None
    ) -> None:
        assert tpcdi_refusal(platform=platform, mode=mode) == PLATFORM_REFUSAL

    @pytest.mark.parametrize("phases", ["throughput", "warmup", "maintenance", "statistics", "load,throughput"])
    def test_other_phases_are_refused(self, phases: str) -> None:
        assert tpcdi_refusal(platform="duckdb", phases=phases) == PHASES_REFUSAL

    @pytest.mark.parametrize("phases", ["generate", "load", "power", "generate,load,power", ["load", "power"], None])
    def test_the_three_phases_are_accepted(self, phases) -> None:
        assert tpcdi_refusal(platform="duckdb", phases=phases) is None

    @pytest.mark.parametrize(("iterations", "refused"), [(None, False), (1, False), (2, True), (10, True)])
    def test_iterations_above_one_are_refused(self, iterations: int | None, refused: bool) -> None:
        expected = ITERATIONS_REFUSAL if refused else None
        assert tpcdi_refusal(platform="duckdb", iterations=iterations) == expected

    def test_official_is_refused(self) -> None:
        assert tpcdi_refusal(platform="duckdb", official=True) is not None

    @pytest.mark.parametrize("name", ["tpcdi", "TPCDI", "TPC-DI", "tpc_di", " tpcdi "])
    def test_every_spelling_of_the_name_is_gated(self, name: str) -> None:
        with pytest.raises(RunRefusedError, match="supports only the generate, load and power phases"):
            refuse_unsupported_run(name, platform="duckdb", phases="throughput")

    @pytest.mark.parametrize("name", ["tpch", "tpcds", None, ""])
    def test_other_benchmarks_are_never_gated(self, name) -> None:
        arguments = {"platform": "snowflake", "phases": "throughput", "iterations": 5, "official": True}
        with pytest.raises(RunRefusedError):
            refuse_unsupported_run("tpcdi", **arguments)
        assert refuse_unsupported_run(name, **arguments) is None


class TestCli:
    def test_local_selector_reaches_phase_validation(self) -> None:
        result = CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", "clickhouse:local", "--phases", "throughput"]
        )
        assert result.exit_code == 2
        assert PHASES_REFUSAL in " ".join(result.output.split())

    def test_a_sql_platform_in_dataframe_mode_is_refused_before_execution(self) -> None:
        result = CliRunner().invoke(cli, [*TPCDI_RUN, "--mode", "dataframe"])
        assert result.exit_code == 2
        assert "supported in SQL mode only" in " ".join(result.output.split())

    def test_polars_in_sql_mode_is_refused_before_execution(self) -> None:
        result = CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", "polars", "--mode", "sql", "--scale", "3"]
        )
        assert result.exit_code == 2
        assert "supported in DataFrame mode only" in " ".join(result.output.split())

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["--iterations", "2", "--phases", "generate,load,power"], ITERATIONS_REFUSAL),
            (["--phases", "throughput"], PHASES_REFUSAL),
            (["--phases", "warmup"], PHASES_REFUSAL),
            (["--phases", "maintenance"], PHASES_REFUSAL),
            (["--phases", "statistics"], PHASES_REFUSAL),
            (["--phases", "load,power,throughput"], PHASES_REFUSAL),
        ],
        ids=["iterations", "throughput", "warmup", "maintenance", "statistics", "mixed"],
    )
    def test_run_exits_2_with_the_exact_message(self, args: list[str], message: str) -> None:
        result = CliRunner().invoke(cli, [*TPCDI_RUN, *args])

        assert result.exit_code == 2
        assert message in " ".join(result.output.split())

    @pytest.mark.parametrize("platform", ["snowflake", "motherduck"])
    def test_other_platforms_exit_2_with_the_platform_reason(self, platform: str) -> None:
        result = CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", platform, "--scale", "3", "--phases", "generate"]
        )

        assert result.exit_code == 2
        assert PLATFORM_REFUSAL in " ".join(result.output.split())

    def test_official_exits_2(self) -> None:
        result = CliRunner().invoke(cli, [*TPCDI_RUN[:-2], "--scale", "10", "--official"])

        assert result.exit_code == 2

    def test_dry_run_on_another_platform_exits_2(self, tmp_path) -> None:
        result = CliRunner().invoke(
            cli,
            ["run", "--benchmark", "tpcdi", "--platform", "snowflake", "--dry-run", str(tmp_path / "preview")],
        )

        assert result.exit_code == 2
        assert PLATFORM_REFUSAL in " ".join(result.output.split())

    def test_other_benchmarks_are_not_refused(self, tmp_path) -> None:
        result = CliRunner().invoke(
            cli, ["run", "--benchmark", "tpch", "--platform", "duckdb", "--dry-run", str(tmp_path / "preview")]
        )

        assert PLATFORM_REFUSAL not in result.output
        assert PHASES_REFUSAL not in result.output


LOCAL_SELECTORS = ["clickhouse", "clickhouse:local", "clickhouse-local"]
SERVER_SELECTORS = ["clickhouse:server", "clickhouse-server"]


class TestClickHouseSelectors:
    @pytest.mark.parametrize("platform", SERVER_SELECTORS)
    def test_cli_admits_server_mode_and_applies_the_tpcdi_gate(self, platform: str) -> None:
        result = CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", platform, "--phases", "throughput"]
        )

        assert result.exit_code == 2
        assert PHASES_REFUSAL in " ".join(result.output.split())

    def test_cli_accepts_bare_clickhouse_and_applies_the_tpcdi_gate(self) -> None:
        result = CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", "clickhouse", "--phases", "throughput"]
        )

        assert result.exit_code == 2
        assert PHASES_REFUSAL in " ".join(result.output.split())

    def test_cli_dry_run_previews_bare_clickhouse_as_clickhouse_local(self, tmp_path) -> None:
        preview = tmp_path / "preview"
        result = CliRunner().invoke(
            cli,
            [
                "run",
                "--benchmark",
                "tpcdi",
                "--platform",
                "clickhouse",
                "--scale",
                "3",
                "--output",
                str(tmp_path / "data"),
                "--dry-run",
                str(preview),
            ],
        )

        assert result.exit_code == 0, result.output
        assert list(preview.glob("tpcdi_clickhouse-local_*.json"))

    @pytest.mark.parametrize("platform", LOCAL_SELECTORS)
    def test_mcp_dry_run_previews_local_selectors_as_clickhouse_local(self, tools, platform: str) -> None:
        response = tools["run_benchmark"](platform=platform, benchmark="tpcdi", scale_factor=3, dry_run=True)

        assert response["status"] == "dry_run"
        assert response["platform"] == "clickhouse-local"

    def test_bare_clickhouse_results_carry_the_clickhouse_local_identity(self, monkeypatch) -> None:
        pytest.importorskip("chdb", reason="ClickHouse Local needs chDB")
        selected: list[str] = []

        def capture(_orchestrator, _config, _system, database_config, *args, **kwargs):
            selected.append(database_config.type)
            raise SystemExit(0)

        monkeypatch.setattr(BenchmarkOrchestrator, "execute_benchmark", capture)
        CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", "clickhouse", "--scale", "3", "--non-interactive"]
        )

        adapter = get_platform_adapter(*selected)
        name = adapter.platform_name
        assert name == get_platform_adapter("clickhouse-local").platform_name
        assert platform_key({"platform": {"name": name}}) == "clickhouse-local"
        assert adapter.tpcdi_hooks().platform == "clickhouse-local"


class TestSparkSelector:
    def test_cli_dry_run_previews_spark_as_pyspark_sql(self, tmp_path) -> None:
        pytest.importorskip("pyspark", reason="PySpark SQL needs pyspark")
        preview = tmp_path / "preview"
        result = CliRunner().invoke(
            cli,
            [
                "run",
                "--benchmark",
                "tpcdi",
                "--platform",
                "spark",
                "--platform-option",
                "table_format=delta",
                "--scale",
                "3",
                "--output",
                str(tmp_path / "data"),
                "--dry-run",
                str(preview),
            ],
        )

        assert result.exit_code == 0, result.output
        assert list(preview.glob("tpcdi_pyspark_*.json"))

    @pytest.mark.parametrize("mode", [None, "sql"])
    def test_mcp_dry_run_previews_spark_as_pyspark_sql(self, tools, mode: str | None) -> None:
        pytest.importorskip("pyspark", reason="PySpark SQL needs pyspark")
        response = tools["run_benchmark"](platform="spark", benchmark="tpcdi", scale_factor=3, mode=mode, dry_run=True)

        assert response["status"] == "dry_run"
        assert response["platform"] == "pyspark"
        assert response["execution_mode"] == "sql"

    def test_spark_results_carry_the_pyspark_sql_identity(self, monkeypatch) -> None:
        pytest.importorskip("pyspark", reason="PySpark SQL needs pyspark")
        selected: list[tuple[str, str]] = []

        def capture(_orchestrator, _config, _system, database_config, *args, **kwargs):
            selected.append((database_config.type, database_config.execution_mode))
            raise SystemExit(0)

        monkeypatch.setattr(BenchmarkOrchestrator, "execute_benchmark", capture)
        CliRunner().invoke(
            cli, ["run", "--benchmark", "tpcdi", "--platform", "spark", "--scale", "3", "--non-interactive"]
        )

        assert selected == [("pyspark", "sql")]

    def test_cli_rejects_a_spark_only_option(self) -> None:
        result = CliRunner().invoke(
            cli,
            [
                "run",
                "--benchmark",
                "tpcdi",
                "--platform",
                "spark",
                "--platform-option",
                "java_home=/opt/java",
                "--scale",
                "3",
                "--non-interactive",
            ],
        )

        assert result.exit_code != 0
        assert "Unknown platform option 'java_home' for platform 'pyspark'" in " ".join(result.output.split())

    def test_spark_dataframe_mode_stays_refused(self) -> None:
        result = CliRunner().invoke(cli, ["run", "--benchmark", "tpcdi", "--platform", "spark", "--mode", "dataframe"])

        assert result.exit_code == 2
        assert "TPC-DI is unavailable" in " ".join(result.output.split())

    def test_other_benchmarks_keep_spark(self) -> None:
        assert tpcdi_target("spark", None, "tpch") == ("spark", None)


class _ToolRegistry:
    def __init__(self) -> None:
        self.functions: dict = {}

    def tool(self, **_):
        def register(function):
            self.functions[function.__name__] = function
            return function

        return register


class _Submitted(Exception):
    pass


def _stub_the_run(monkeypatch) -> list[tuple[str, str, str | None]]:
    reached: list[tuple[str, str, str | None]] = []

    def run(*, database_config, output_root, adapter_factory, **_):
        adapter = adapter_factory(
            execution_mode=database_config.execution_mode,
            output_root=output_root,
            phases=SimpleNamespace(load=True, execute=True, qualify=False),
        )
        reached.append((database_config.type, database_config.execution_mode, adapter.table_format))
        tpcdi_runtime(adapter)
        raise RuntimeError("run stubbed")

    monkeypatch.setattr("benchbox.core.run_service.execute_run", run)
    return reached


def _run_over_mcp(entry: str, tools, monkeypatch, tmp_path, options: dict | None) -> str:
    call = {"platform": "spark", "benchmark": "tpcdi", "scale_factor": 0.01, "platform_options": options}
    if entry == "run_benchmark":
        return json.dumps(tools["run_benchmark"](**call))
    submitted: list[dict] = []

    def submit(_principal, request, **_):
        submitted.append(request)
        raise _Submitted

    registry = _ToolRegistry()
    register_durable_job_tools(registry, SimpleNamespace(repository=SimpleNamespace(submit=submit)))
    monkeypatch.setattr("benchbox.mcp.jobs.authenticated_principal", lambda: SimpleNamespace(principal_id="tenant"))
    with pytest.raises(_Submitted):
        anyio.run(functools.partial(registry.functions["start_benchmark"], **call))
    job = SimpleNamespace(request=submitted[0], execution_id="mcp_spark")
    try:
        return json.dumps(DurableJobWorker._execute_benchmark(job, tmp_path))
    except (RunRefusedError, RuntimeError) as exc:
        return str(exc)


class TestSparkOverMcp:
    @pytest.mark.parametrize("entry", ["run_benchmark", "start_benchmark"])
    def test_delta_reaches_the_pyspark_sql_run(self, entry: str, tools, monkeypatch, tmp_path) -> None:
        pytest.importorskip("pyspark", reason="PySpark SQL needs pyspark")
        monkeypatch.chdir(tmp_path)
        reached = _stub_the_run(monkeypatch)

        response = _run_over_mcp(entry, tools, monkeypatch, tmp_path, {"table_format": "delta"})

        assert reached == [("pyspark", "sql", "delta")]
        assert "run stubbed" in response

    @pytest.mark.parametrize("entry", ["run_benchmark", "start_benchmark"])
    def test_without_delta_the_run_is_refused(self, entry: str, tools, monkeypatch, tmp_path) -> None:
        pytest.importorskip("pyspark", reason="PySpark SQL needs pyspark")
        monkeypatch.chdir(tmp_path)
        reached = _stub_the_run(monkeypatch)

        response = _run_over_mcp(entry, tools, monkeypatch, tmp_path, None)

        assert reached == [("pyspark", "sql", "parquet")]
        assert "TPC-DI on pyspark needs --platform-option table_format=delta" in response

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            ({"table_format": "avro"}, "Platform option 'table_format' has an unsupported value"),
            ({"java_home": "/opt/java"}, "Platform option 'java_home' is not authorized for MCP"),
        ],
    )
    def test_options_pyspark_does_not_take_are_rejected(self, tools, options: dict, message: str) -> None:
        response = tools["run_benchmark"](
            platform="spark", benchmark="tpcdi", scale_factor=3, platform_options=options, dry_run=True
        )

        assert response["status"] == "failed"
        assert message in json.dumps(response)

    def test_table_format_stays_closed_for_spark_on_other_benchmarks(self, tools) -> None:
        response = tools["run_benchmark"](
            platform="spark", benchmark="tpch", platform_options={"table_format": "delta"}, dry_run=True
        )

        assert "Platform option 'table_format' is not authorized for MCP" in json.dumps(response)

    def test_table_format_is_refused_in_dataframe_mode(self, tools) -> None:
        response = tools["run_benchmark"](
            platform="pyspark", benchmark="tpch", platform_options={"table_format": "delta"}, dry_run=True
        )

        assert "applies to SQL mode only" in json.dumps(response)


class TestPythonEntryPoints:
    def test_execute_run_refuses_a_wrong_platform_before_touching_the_benchmark(self) -> None:
        with pytest.raises(RunRefusedError, match="TPC-DI is unavailable"):
            execute_run(
                config=_config(),
                benchmark_instance=object(),
                database_config=SimpleNamespace(type="snowflake"),
                system_profile=None,
                platform_config=None,
                output_root=None,
                phases_to_run=["generate"],
                adapter_factory=lambda **_: None,
                verbosity=None,
            )

    def test_execute_run_refuses_other_phases(self) -> None:
        with pytest.raises(RunRefusedError, match="supports only the generate, load and power phases"):
            execute_run(
                config=_config(),
                benchmark_instance=object(),
                database_config=SimpleNamespace(type="duckdb"),
                system_profile=None,
                platform_config=None,
                output_root=None,
                phases_to_run=["load", "throughput"],
                adapter_factory=lambda **_: None,
                verbosity=None,
            )

    def test_lifecycle_refuses_another_platform(self) -> None:
        from benchbox.core.runner.runner import run_benchmark_lifecycle

        with pytest.raises(RunRefusedError):
            run_benchmark_lifecycle(_config(), SimpleNamespace(type="snowflake"), None)

    def test_dry_run_executor_refuses_another_platform(self, tmp_path) -> None:
        with pytest.raises(RunRefusedError):
            DryRunExecutor(output_dir=tmp_path).execute_dry_run(_config(), None, SimpleNamespace(type="snowflake"))

    def test_core_backstop_refuses_a_non_duckdb_adapter_before_touching_the_connection(self, tmp_path) -> None:
        benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "data")
        adapter = SimpleNamespace(platform_name="DuckLake")

        with pytest.raises(RunRefusedError, match="TPC-DI is unavailable"):
            benchmark.run_skipped_data_load(adapter, object())

    def test_generate_data_runs_the_library_and_returns_the_staging_directory(self, tmp_path, monkeypatch) -> None:
        benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "data")
        staging = tmp_path / "staging"
        monkeypatch.setattr(
            benchmark, "generate_source_data", lambda timeout_seconds=None: SimpleNamespace(output_dir=staging)
        )

        assert benchmark.generate_data() == [staging]


@pytest.fixture(scope="module")
def tools():
    from benchbox.mcp import create_server

    return get_tool_functions(create_server())


class TestMcpSurface:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"phases": "throughput"}, PHASES_REFUSAL),
            ({"phases": "warmup"}, PHASES_REFUSAL),
            ({"iterations": 2}, ITERATIONS_REFUSAL),
            ({"platform": "snowflake"}, PLATFORM_REFUSAL),
            ({"platform": "snowflake", "dry_run": True}, PLATFORM_REFUSAL),
            ({"mode": "dataframe"}, "supported in SQL mode only (--platform duckdb); DataFrame mode is not supported"),
            ({"phases": "throughput", "validate_only": True}, PHASES_REFUSAL),
        ],
    )
    def test_run_tool_refuses(self, tools, kwargs: dict, message: str) -> None:
        call = {"platform": "duckdb", "benchmark": "tpcdi", "scale_factor": 3, **kwargs}

        response = tools["run_benchmark"](**call)

        assert response["status"] == "failed"
        assert message in json.dumps(response)

    def test_discovery_reports_the_registry_status_without_an_unavailable_note(self) -> None:
        from benchbox.mcp.tools.discovery import _get_benchmark_info_impl, build_benchmark_payload

        payload = build_benchmark_payload("tpcdi")
        info = _get_benchmark_info_impl("tpcdi")

        assert payload["support_status"] == get_all_benchmarks()["tpcdi"]["support_status"]
        assert "unavailable" not in payload
        assert "unavailable" not in info


class TestRegistry:
    def test_status_description_and_scales(self) -> None:
        entry = get_all_benchmarks()["tpcdi"]

        assert entry["support_status"] == "beta"
        assert entry["description"] == REGISTRY_DESCRIPTION
        assert entry["default_scale"] == 5.0
        assert entry["scale_options"] == [0.01, 0.1, 1.0, 3.0, 5.0, 10.0, 100.0]

    def test_beta_status_needs_three_admitted_platforms(self) -> None:
        entry = get_all_benchmarks()["tpcdi"]

        if entry["support_status"] == "beta":
            assert len({platform for platform, _ in admitted_keys()}) >= 3


class _SettingHooks(TPCDIHooks):
    platform = "duckdb"

    def __init__(self, settings: dict[str, str | int]) -> None:
        self._settings = settings

    def harness_settings(self) -> dict[str, str | int]:
        return self._settings


class TestHarnessSettings:
    def test_hook_settings_are_recorded_once_as_harness_entries(self) -> None:
        ledger = AppliedTuningLedger()
        hooks = _SettingHooks({"session_timezone": "UTC", "join_use_nulls": 1})
        adapter = SimpleNamespace(tpcdi_hooks=lambda: hooks, _applied_tuning_ledger=ledger)

        tpcdi_runtime(adapter)
        tpcdi_runtime(adapter)

        assert [(entry.statement, entry.phase, entry.status, entry.mechanism) for entry in ledger.statements] == [
            (
                "tpcdi session SETTINGS session_timezone = 'UTC', join_use_nulls = 1",
                PHASE_SESSION,
                HARNESS_DEFAULT,
                "harness_required",
            )
        ]
        assert not any(entry.is_tuning for entry in ledger.statements)

    def test_hooks_without_settings_record_nothing(self) -> None:
        ledger = AppliedTuningLedger()
        adapter = SimpleNamespace(tpcdi_hooks=lambda: _SettingHooks({}), _applied_tuning_ledger=ledger)

        tpcdi_runtime(adapter)

        assert ledger.statements == []


class TestUatEnumeration:
    def test_group_selected_tpcdi_runs_on_duckdb_and_is_recorded_as_pruned_elsewhere(self) -> None:
        from tests.uat.config import validate_config
        from tests.uat.phases import enumerate as enum_phase

        config = validate_config(
            {
                "name": "group-accounting",
                "platforms": {"include": ["duckdb", "snowflake"]},
                "benchmarks": {"groups": ["tpc"]},
                "scales": {"rungs": [0.01]},
            }
        )

        result = enum_phase.enumerate_cells_with_pruning(config)

        assert {cell.platform for cell in result.cells if cell.benchmark == "tpcdi"} == {"duckdb"}
        reasons = {row.platform: row.reason for row in result.compatibility_pruned if row.benchmark == "tpcdi"}
        assert reasons == {"snowflake": PLATFORM_REFUSAL}
