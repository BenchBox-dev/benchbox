from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.benchmark_registry import get_presort_table_configs
from benchbox.core.config import BenchmarkConfig
from benchbox.core.run_service import RunRefusedError
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import DatabaseConfig
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.tpch import TPCH
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ADAPTERS = {"pandas-df": PandasDataFrameAdapter}


def _organization(output_format: str = "parquet", **extra: object) -> dict[str, object]:
    return {"table_configs": get_presort_table_configs("tpch"), "output_format": output_format, **extra}


PARQUET_REQUESTS = {
    "parquet-sorted": _organization(),
    "partitioned": _organization(table_partition_configs={"lineitem": ["l_returnflag"]}),
    "sorted-parts": _organization(parts=2),
    "clustered": {"table_cluster_configs": {"lineitem": ["l_shipdate"]}, "output_format": "parquet"},
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(DATA_ORGANIZATION_ENV, raising=False)
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))


def _run(platform: str, benchmark: TPCH, adapter: object | None = None, **options: object):
    return run_benchmark_lifecycle(
        BenchmarkConfig(
            name="tpch",
            display_name="TPC-H",
            scale_factor=0.01,
            queries=["6"],
            options={"ignore_memory_warnings": True, **options},
        ),
        DatabaseConfig(type=platform, name=platform, execution_mode="dataframe"),
        None,
        platform_adapter=adapter or ADAPTERS[platform](),
        benchmark_instance=benchmark,
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        enable_resource_monitoring=False,
    )


def _files(directory: Path) -> list[Path]:
    return [path for path in directory.rglob("*") if path.is_file()]


def _record_revenue(adapter: PandasDataFrameAdapter) -> list[tuple]:
    rows: list[tuple] = []
    execute = adapter.execute_query

    def record(*args: object, **kwargs: object) -> dict:
        result = execute(*args, **kwargs)
        rows.append(result["first_row"])
        return result

    adapter.execute_query = record
    return rows


def _assert_revenue_matches(revenue: list[tuple], benchmark: TPCH, data: Path) -> None:
    (exact,) = _duckdb_revenue(benchmark, data)
    assert isinstance(exact, Decimal)
    assert {type(total) for (total,) in revenue} == {float}
    assert [total for (total,) in revenue] == pytest.approx([float(exact)] * len(revenue), rel=1e-12)


def _duckdb_revenue(benchmark: TPCH, data: Path) -> tuple:
    files = [str(path) for path in data.rglob("*.parquet") if "lineitem" in str(path.relative_to(data))]
    with duckdb.connect() as connection:
        connection.read_parquet(files).create_view("lineitem")
        return connection.execute(benchmark.get_query(6)).fetchone()


@pytest.mark.parametrize("request_name", PARQUET_REQUESTS)
def test_organized_parquet_run_totals_money_as_duckdb_does(tmp_path: Path, request_name: str) -> None:
    data = tmp_path / "data"
    benchmark = TPCH(scale_factor=0.01, output_dir=data, data_organization=PARQUET_REQUESTS[request_name])
    adapter = PandasDataFrameAdapter()
    revenue = _record_revenue(adapter)

    result = _run("pandas-df", benchmark, adapter)

    assert {query["status"] for query in result.query_results} == {"SUCCESS"}
    _assert_revenue_matches(revenue, benchmark, Path(benchmark.output_dir))


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("adapter", [PandasDataFrameAdapter, PolarsDataFrameAdapter])
def test_sorted_open_tables_are_refused_before_generation(tmp_path: Path, adapter: type, table_format: str) -> None:
    data = tmp_path / "data"
    benchmark = TPCH(scale_factor=0.01, output_dir=data, data_organization=_organization(table_format))

    with pytest.raises(RunRefusedError, match=f"cannot load sorted or organized {table_format} tables in DataFrame"):
        _run("dataframe", benchmark, adapter())

    assert _files(data) == []


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_sorted_open_table_request_on_the_command_line_is_refused(tmp_path: Path, table_format: str) -> None:
    result, output, data = _invoke(tmp_path, "polars-df", ["--presort", f"{table_format}-sorted"])

    assert result != 0
    assert "Use --presort parquet-sorted, or run a SQL platform." in output
    assert _files(data) == []


def test_plain_decimal_parquet_table_format_is_refused_before_generation(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with pytest.raises(RuntimeError, match="does not support table format 'parquet'"):
        _run("pandas-df", TPCH(scale_factor=0.01, output_dir=data), table_format="parquet")
    assert _files(data) == []


def test_implicit_dataframe_adapter_checks_memory_before_generation(tmp_path: Path, monkeypatch) -> None:
    from benchbox.core.runner import runner

    data = tmp_path / "data"
    adapter = PolarsDataFrameAdapter()
    monkeypatch.setattr(runner, "get_platform_adapter", lambda *a, **kw: adapter)

    def refuse(benchmark, config, platform):
        raise MemoryError(f"not enough memory for {platform}")

    monkeypatch.setattr(runner, "refuse_insufficient_generation_memory", refuse)
    with pytest.raises(MemoryError, match="not enough memory for"):
        run_benchmark_lifecycle(
            BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01),
            DatabaseConfig(type="polars-df", name="polars-df", execution_mode="dataframe"),
            None,
            benchmark_instance=TPCH(scale_factor=0.01, output_dir=data),
            phases=LifecyclePhases(generate=True, load=True, execute=False),
            enable_resource_monitoring=False,
        )
    assert _files(data) == []


def test_load_only_rejects_unsupported_format_before_generation(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with pytest.raises(RuntimeError, match="does not support table format 'hudi'"):
        run_benchmark_lifecycle(
            BenchmarkConfig(
                name="tpch",
                display_name="TPC-H",
                scale_factor=0.01,
                test_execution_type="load_only",
                options={"table_format": "hudi"},
            ),
            DatabaseConfig(type="duckdb", name="duckdb"),
            None,
            platform_adapter=DuckDBAdapter(),
            benchmark_instance=TPCH(scale_factor=0.01, output_dir=data),
            phases=LifecyclePhases(generate=True, load=True, execute=False),
            enable_resource_monitoring=False,
        )
    assert _files(data) == []


def test_unsupported_table_format_is_refused_before_any_file_is_written(tmp_path: Path) -> None:
    data = tmp_path / "data"
    benchmark = TPCH(scale_factor=0.01, output_dir=data)

    with pytest.raises(RuntimeError, match="does not support table format 'hudi'"):
        _run("duckdb", benchmark, adapter=DuckDBAdapter(), table_format="hudi")

    assert _files(data) == []


@pytest.mark.parametrize(
    "layout",
    [
        ["--presort", "parquet-sorted"],
        ["--presort", "parquet-sorted", "--file-layout", "parts=2"],
        ["--file-layout", "partition=lineitem.l_returnflag"],
    ],
    ids=["sorted", "parts", "partition"],
)
def test_command_line_layout_request_runs_on_pandas(tmp_path: Path, layout: list[str]) -> None:
    result, output, data = _invoke(tmp_path, "pandas-df", [*layout, "--queries", "6"])

    assert result == 0, output
    assert any(data.rglob("*.parquet"))


@pytest.mark.parametrize("platform", ADAPTERS)
def test_tuning_file_with_sort_keys_is_refused(tmp_path: Path, platform: str) -> None:
    tuning = Path(__file__).parents[3] / "examples/tunings/duckdb/tpch_tuned.yaml"

    result, output, data = _invoke(tmp_path, platform, ["--tuning", str(tuning)])

    assert result != 0
    assert "Tuning type 'sorting' is not supported" in output
    assert _files(data) == []


def _invoke(tmp_path: Path, platform: str, layout: list[str]) -> tuple[int, str, Path]:
    data = tmp_path / "data"
    arguments = ["run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01", "--output", str(data)]
    result = CliRunner().invoke(cli, [*arguments, "--non-interactive", "--ignore-memory-warnings", *layout])

    return result.exit_code, " ".join(result.output.split()), data


@pytest.mark.parametrize("prior", [{"data_organization": _organization()}, {}], ids=["sorted", "table-format"])
def test_cached_parquet_dataset_totals_money_as_duckdb_does(tmp_path: Path, prior: dict[str, object]) -> None:
    data = tmp_path / "data"
    writer = TPCH(scale_factor=0.01, output_dir=data, **prior)
    if not prior:
        from benchbox.utils.native_datagen import bind_native_output

        bind_native_output(writer, "parquet", "zstd")
    writer.generate_data()
    benchmark = TPCH(scale_factor=0.01, output_dir=data)
    adapter = PandasDataFrameAdapter()
    revenue = _record_revenue(adapter)

    adapter.run_benchmark(
        benchmark,
        benchmark_config=BenchmarkConfig(
            name="tpch", display_name="TPC-H", scale_factor=0.01, queries=["6"], options={}
        ),
        data_dir=data,
    )

    _assert_revenue_matches(revenue, benchmark, data)


@pytest.mark.parametrize("platform", ADAPTERS)
@pytest.mark.parametrize("layout", [None, {"parts": 2}])
def test_plain_run_still_succeeds(tmp_path: Path, platform: str, layout: dict[str, int] | None) -> None:
    result = _run(platform, TPCH(scale_factor=0.01, output_dir=tmp_path / "data", data_organization=layout))

    assert result.validation_status != "FAILED"
    assert {query["status"] for query in result.query_results} == {"SUCCESS"}
