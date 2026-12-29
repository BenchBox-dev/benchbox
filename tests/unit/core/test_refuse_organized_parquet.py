from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.clickbench import ClickBench
from benchbox.core.benchmark_registry import get_presort_table_configs
from benchbox.core.config import BenchmarkConfig
from benchbox.core.run_service import RunRefusedError, refuse_organized_parquet
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import DatabaseConfig
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.tpcdi import TPCDI
from benchbox.tpch import TPCH
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ADAPTERS = {"polars-df": PolarsDataFrameAdapter, "pandas-df": PandasDataFrameAdapter}
REFUSAL = "exact decimal arithmetic is not supported yet"


def _organization(output_format: str = "parquet", **extra: object) -> dict[str, object]:
    return {"table_configs": get_presort_table_configs("tpch"), "output_format": output_format, **extra}


REQUESTS = {
    "parquet-sorted": _organization(),
    "delta-sorted": _organization("delta"),
    "iceberg-sorted": _organization("iceberg"),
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


@pytest.mark.parametrize("platform", ADAPTERS)
@pytest.mark.parametrize("request_name", REQUESTS)
def test_organized_request_is_refused_before_any_file_is_written(
    tmp_path: Path, platform: str, request_name: str
) -> None:
    data = tmp_path / "data"
    benchmark = TPCH(scale_factor=0.01, output_dir=data, data_organization=REQUESTS[request_name])

    with pytest.raises(RunRefusedError, match=REFUSAL):
        _run(platform, benchmark)

    assert _files(data) == []


@pytest.mark.parametrize("platform", ADAPTERS)
def test_plain_decimal_parquet_is_refused_before_generation(tmp_path: Path, platform: str) -> None:
    data = tmp_path / "data"
    with pytest.raises(RunRefusedError, match="--table-format parquet"):
        _run(platform, TPCH(scale_factor=0.01, output_dir=data), table_format="parquet")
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
        ["--presort", "delta-sorted"],
        ["--presort", "iceberg-sorted"],
        ["--presort", "parquet-sorted", "--file-layout", "parts=2"],
        ["--file-layout", "partition=lineitem.l_returnflag"],
    ],
    ids=["sorted", "delta", "iceberg", "parts", "partition"],
)
@pytest.mark.parametrize("platform", ADAPTERS)
def test_command_line_layout_request_is_refused(tmp_path: Path, platform: str, layout: list[str]) -> None:
    output, data = _invoke(tmp_path, platform, layout)

    assert REFUSAL in output
    assert _files(data) == []


@pytest.mark.parametrize("platform", ADAPTERS)
def test_tuning_file_with_sort_keys_is_refused(tmp_path: Path, platform: str) -> None:
    tuning = Path(__file__).parents[3] / "examples/tunings/duckdb/tpch_tuned.yaml"

    output, data = _invoke(tmp_path, platform, ["--tuning", str(tuning)])

    assert "Tuning type 'sorting' is not supported" in output
    assert _files(data) == []


def _invoke(tmp_path: Path, platform: str, layout: list[str]) -> tuple[str, Path]:
    data = tmp_path / "data"
    arguments = ["run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01", "--output", str(data)]
    result = CliRunner().invoke(cli, [*arguments, "--non-interactive", "--ignore-memory-warnings", *layout])

    assert result.exit_code != 0
    return " ".join(result.output.split()), data


@pytest.mark.parametrize("platform", ADAPTERS)
@pytest.mark.parametrize("prior", [{"data_organization": _organization()}, {}], ids=["sorted", "table-format"])
def test_cached_parquet_dataset_is_not_loaded(tmp_path: Path, platform: str, prior: dict[str, object]) -> None:
    data = tmp_path / "data"
    writer = TPCH(scale_factor=0.01, output_dir=data, **prior)
    if not prior:
        from benchbox.utils.native_datagen import bind_native_output

        bind_native_output(writer, "parquet", "zstd")
    writer.generate_data()
    before = _files(data)

    with pytest.raises(RunRefusedError, match=REFUSAL):
        ADAPTERS[platform]().run_benchmark(
            TPCH(scale_factor=0.01, output_dir=data),
            benchmark_config=BenchmarkConfig(
                name="tpch",
                display_name="TPC-H",
                scale_factor=0.01,
                queries=["6"],
                options={},
            ),
            data_dir=data,
        )

    assert _files(data) == before


@pytest.mark.parametrize("platform", ADAPTERS)
@pytest.mark.parametrize("layout", [None, {"parts": 2}])
def test_plain_run_still_succeeds(tmp_path: Path, platform: str, layout: dict[str, int] | None) -> None:
    result = _run(platform, TPCH(scale_factor=0.01, output_dir=tmp_path / "data", data_organization=layout))

    assert result.validation_status != "FAILED"
    assert {query["status"] for query in result.query_results} == {"SUCCESS"}


@pytest.mark.parametrize("column_type", ["DECIMAL(12,2)", "DOUBLE"])
def test_layout_request_without_declared_decimals_is_decided_by_the_files(tmp_path: Path, column_type: str) -> None:
    layout = {"table_partition_configs": {"hits": ["AdvEngineID"]}, "output_format": "parquet"}
    benchmark = ClickBench(scale_factor=0.01, output_dir=tmp_path / "data", data_organization=layout)
    file = tmp_path / "hits.parquet"
    duckdb.sql(f"SELECT 1::{column_type} AS amount").write_parquet(str(file))

    refuse_organized_parquet("polars-df", benchmark)
    if column_type == "DOUBLE":
        refuse_organized_parquet("polars-df", benchmark, [file])
    else:
        with pytest.raises(RunRefusedError, match=REFUSAL):
            refuse_organized_parquet("polars-df", benchmark, [file])


def test_datafusion_dataframe_accepts_a_sorted_request(tmp_path: Path) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "data", data_organization=_organization())

    result = _run("datafusion-df", benchmark, DataFusionDataFrameAdapter())

    assert {query["status"] for query in result.query_results} == {"SUCCESS"}


def test_only_platforms_without_exact_decimals_are_refused() -> None:
    benchmark = TPCH(scale_factor=0.01, data_organization=_organization())
    refused = set()
    for platform in ("polars-df", "pandas-df", "pyspark-df", "pyspark", "datafusion-df", "dask-df"):
        try:
            refuse_organized_parquet(platform, benchmark)
        except RunRefusedError:
            refused.add(platform)

    assert refused == {"polars-df", "pandas-df"}


def test_tpcdi_source_file_requests_are_left_to_tpcdi(monkeypatch: pytest.MonkeyPatch) -> None:
    benchmark = TPCDI(scale_factor=3)
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, '{"parts": 2, "output_format": "text"}')

    assert refuse_organized_parquet("polars-df", benchmark) is None
    assert refuse_organized_parquet("polars-df", benchmark._impl) is None
