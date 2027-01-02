from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.benchmark_registry import get_all_benchmarks, get_public_benchmark_class
from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.run_service import RunRefusedError
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.system import SystemProfiler
from benchbox.utils.datagen_backend import DIRECT_PARQUET_BENCHMARKS
from tests.utilities.lakesail_server import require_lakesail_server
from tests.utilities.local_tlc import local_tlc
from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable
from tests.utilities.session_isolation import own_environment

pytest.importorskip("benchbox_datagen")
pytest.importorskip("datafusion")
pq = pytest.importorskip("pyarrow.parquet")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCALE = 0.01
NATIVE_WRITER = b"benchbox-datagen-0"
UNSUPPORTED_BY_DATAFUSION = {"vector_search"}
SOURCE_PARQUET = {"tpcds_obt"}


def _generate(root: Path, name: str = "tpch", platform: str = "datafusion", adapter=None, **options):
    config = BenchmarkConfig(name=name, display_name=name, scale_factor=SCALE, options=options)
    if adapter is None:
        config.test_execution_type = "data_only"
    benchmark = get_benchmark_instance(config, None)
    run_benchmark_lifecycle(
        config,
        DatabaseConfig(type=platform, name=platform),
        None,
        platform_adapter=adapter,
        benchmark_instance=benchmark,
        phases=LifecyclePhases(generate=True, load=adapter is not None, execute=False),
        output_root=str(root),
        enable_resource_monitoring=False,
    )
    return benchmark


def _datafusion(working_dir: Path):
    from benchbox.platforms.datafusion import DataFusionAdapter

    return DataFusionAdapter(working_dir=str(working_dir), memory_limit="1G")


def _files_of(paths) -> list[Path]:
    return [Path(item) for value in paths.values() for item in (value if isinstance(value, list) else [value])]


def _files(paths) -> list[Path]:
    return [found for path in _files_of(paths) for found in (path.rglob("*.parquet") if path.is_dir() else [path])]


@pytest.fixture(scope="module")
def datasets(tmp_path_factory):
    root = tmp_path_factory.mktemp("tpch")
    native = _generate(root / "tpch_sf001")
    text = _generate(root / "tpch_sf001", table_format="text")
    return SimpleNamespace(native=native, text=text, root=root)


def test_the_default_and_text_datasets_do_not_share_a_folder(datasets):
    assert datasets.native.output_dir.name == "tpch_sf001__format_parquet"
    assert datasets.text.output_dir.name == "tpch_sf001"
    assert {path.suffix for path in _files(datasets.text.tables)} == {".tbl"}
    for path in _files(datasets.native.tables):
        assert pq.read_metadata(path).metadata[b"benchbox.parquet_writer"] == NATIVE_WRITER


@pytest.mark.usefixtures("local_tlc")
@pytest.mark.parametrize("name", sorted((DIRECT_PARQUET_BENCHMARKS | SOURCE_PARQUET) - UNSUPPORTED_BY_DATAFUSION))
def test_datafusion_scans_native_parquet_by_default(tmp_path, name):
    adapter = _datafusion(tmp_path / "working")

    benchmark = _generate(tmp_path / "data", name, adapter=adapter)

    files = _files(adapter._queried_files)
    assert files
    assert sorted(files) == sorted(_files(benchmark.tables))
    assert not [path for path in (tmp_path / "working").rglob("*") if path.is_file()]
    for path in files:
        assert ("__format_parquet" in str(path)) is (name not in SOURCE_PARQUET)
        assert pq.read_metadata(path).row_group(0).num_rows <= 122_880


def test_a_benchmark_without_a_native_binding_uses_the_shared_converter(tmp_path):
    adapter = _datafusion(tmp_path / "working")

    _generate(tmp_path / "data", adapter=adapter, datagen_backend="legacy")

    writers = {pq.read_metadata(path).metadata[b"benchbox.parquet_writer"] for path in _files(adapter._queried_files)}
    assert writers and NATIVE_WRITER not in writers


@pytest.mark.parametrize("name", sorted(UNSUPPORTED_BY_DATAFUSION))
def test_datafusion_refuses_the_benchmarks_it_cannot_run(tmp_path, name):
    with pytest.raises(RunRefusedError, match="datafusion"):
        _generate(tmp_path / "data", name, adapter=_datafusion(tmp_path / "working"))


@pytest.mark.parametrize("name", sorted(SOURCE_PARQUET))
def test_parquet_sources_use_one_folder_on_every_engine(tmp_path, name):
    default_engine = _generate(tmp_path / "data", name, platform="datafusion")
    text_first_engine = _generate(tmp_path / "data", name, platform="duckdb")

    assert default_engine.output_dir == text_first_engine.output_dir == tmp_path / "data"


def test_text_left_by_an_earlier_run_is_converted_with_the_native_layout(datasets, tmp_path):
    adapter = _datafusion(tmp_path / "working")
    adapter.table_mode = "native"
    adapter._table_schemas = adapter._get_benchmark_schema(datasets.text)

    adapter.load_data(datasets.text, adapter.create_connection(), datasets.text.output_dir)

    lineitem = pq.ParquetFile(tmp_path / "working" / "lineitem.parquet")
    column = lineitem.schema.column(lineitem.schema_arrow.get_field_index("l_extendedprice"))
    assert column.physical_type == "INT64"
    assert max(lineitem.metadata.row_group(i).num_rows for i in range(lineitem.num_row_groups)) <= 122_880


def _answers(adapter, benchmark) -> dict[str, list]:
    connection = adapter.create_connection()
    adapter._table_schemas = adapter._get_benchmark_schema(benchmark)
    adapter.load_data(benchmark, connection, benchmark.output_dir)
    queries = benchmark.get_queries(dialect="datafusion")
    return {key: sorted(map(repr, connection.sql(sql).to_arrow_table().to_pylist())) for key, sql in queries.items()}


def test_tpch_answers_match_between_text_and_native_parquet(datasets, tmp_path):
    native = _answers(_datafusion(tmp_path / "native"), datasets.native)
    converted = _answers(_datafusion(tmp_path / "text"), datasets.text)

    assert len(native) == 22
    assert converted == native


@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask", "pyspark", "lakesail"])
def test_dataframe_answers_match_between_text_and_native_parquet(request, monkeypatch, datasets, tmp_path, engine):
    from benchbox.core.equivalence.dataframe_surface import materialize_rows
    from benchbox.core.tpch.dataframe_queries import TPCH_DATAFRAME_QUERIES
    from benchbox.platforms import get_adapter

    own_environment(monkeypatch, ["MALLOC_TRIM_THRESHOLD_", "PYTHONHASHSEED", "__DASK_PARENT_PID", "_RJEM_MALLOC_CONF"])
    if engine == "lakesail":
        require_lakesail_server()
        request.getfixturevalue("local_spark_gateway")
        request.getfixturevalue("spark_runtime_environment")
    else:
        pytest.importorskip(engine)
    if engine == "pyspark":
        if not pyspark_usable():
            pytest.skip(pyspark_skip_reason())
        request.getfixturevalue("local_spark_gateway")
        request.getfixturevalue("spark_runtime_environment")
        request.getfixturevalue("pyspark_test_environment")

    def rows(result):
        if engine not in {"pyspark", "lakesail"}:
            return materialize_rows(result)
        return [tuple(row) for row in getattr(result, "native", result).collect()]

    def answers(benchmark, directory):
        options = {
            "datafusion": {"working_dir": str(tmp_path / directory)},
            "pyspark": {"driver_memory": "1g"},
        }.get(engine, {})
        adapter = get_adapter(engine, mode="dataframe", **options)
        if close := getattr(adapter, "close", None):
            request.addfinalizer(close)
        context = adapter.load_benchmark_into_context(benchmark, Path(benchmark.output_dir), scale_factor=SCALE)
        return {
            query.query_id: sorted(
                repr(tuple(round(value, 4) if isinstance(value, float) else value for value in row))
                for row in rows(query.execute(context, adapter.family))
            )
            for query in TPCH_DATAFRAME_QUERIES.get_all_queries()
        }

    native = answers(datasets.native, "native")

    assert len(native) == 22
    assert answers(datasets.text, "text") == native


@pytest.mark.parametrize("name", ["tpch", "tpcds", "ssb", "clickbench", "h2odb", "flightdata"])
@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask", "pyspark", "lakesail"])
def test_dataframe_engines_convert_nothing_by_default(datasets, tmp_path, caplog, engine, name):
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    benchmark = _generate(datasets.root / f"{name}_sf001", name, platform=f"{engine}-df")
    loader = DataFrameDataLoader(platform=engine, cache_dir=tmp_path)

    prepared = loader.prepare_benchmark_data(benchmark, SCALE, benchmark.output_dir)

    generated = _files(benchmark.tables)
    assert {path.suffix for path in generated} == {".parquet"}
    assert sorted(_files(prepared)) == sorted(generated)
    assert "Conversion to" not in caplog.text


@pytest.mark.parametrize("name", ["tpch", "tpcds"])
@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask"])
def test_dataframe_engines_scan_the_generated_files(datasets, monkeypatch, tmp_path, engine, name):
    from benchbox.platforms import get_adapter

    own_environment(monkeypatch, ["MALLOC_TRIM_THRESHOLD_", "PYTHONHASHSEED", "__DASK_PARENT_PID", "_RJEM_MALLOC_CONF"])
    pytest.importorskip(engine)
    benchmark = _generate(datasets.root / f"{name}_sf001", name, platform=f"{engine}-df")
    options = {"working_dir": str(tmp_path / "working")} if engine == "datafusion" else {}
    adapter = get_adapter(engine, mode="dataframe", **options)
    scanned = {}
    load_table = adapter.load_table

    def spy(ctx, table_name, file_paths, *args, **kwargs):
        scanned[table_name] = file_paths
        return load_table(ctx, table_name, file_paths, *args, **kwargs)

    monkeypatch.setattr(adapter, "load_table", spy)
    try:
        adapter.load_benchmark_into_context(benchmark, Path(benchmark.output_dir), scale_factor=SCALE)
    finally:
        if close := getattr(adapter, "close", None):
            close()

    assert sorted(_files(scanned)) == sorted(_files(benchmark.tables))


def test_pandas_reads_explicit_text_as_text(datasets, tmp_path):
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    loader = DataFrameDataLoader(platform="pandas", cache_dir=tmp_path)

    prepared = loader.prepare_benchmark_data(datasets.text, SCALE, datasets.text.output_dir)

    assert sorted(_files_of(prepared)) == sorted(_files_of(datasets.text.tables))


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("datafusion", "parquet"),
        ("polars-df", "parquet"),
        ("pandas-df", "parquet"),
        ("dask-df", "parquet"),
        ("emr-serverless", "parquet"),
        ("duckdb", None),
    ],
)
def test_dry_run_previews_the_default_format(tmp_path, monkeypatch, platform, expected):
    if platform in CLOUD_SPARK:
        adapter = _managed_spark_adapter(platform)
        monkeypatch.setattr("benchbox.core.dryrun.get_platform_adapter", lambda *_args, **_kwargs: adapter)
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=SCALE)

    result = DryRunExecutor(output_dir=tmp_path).execute_dry_run(
        config, SystemProfiler().get_system_profile(), DatabaseConfig(type=platform, name=platform)
    )

    assert result.benchmark_config["options"].get("table_format") == expected


def test_motherduck_accepts_the_default_data(datasets, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    from benchbox.platforms.motherduck import MotherDuckAdapter

    benchmark = _generate(datasets.root / "tpch_sf001", platform="motherduck")
    adapter = MotherDuckAdapter(token="token")
    adapter.requested_table_format = "parquet"
    connection = duckdb.connect()
    adapter.create_schema(benchmark, connection)

    stats, _, _ = adapter.load_data(benchmark, connection, benchmark.output_dir)

    assert stats["lineitem"] == connection.execute("SELECT count(*) FROM lineitem").fetchone()[0] > 0


CLOUD_SPARK = {
    "glue": ("aws.glue_adapter", "AWSGlueAdapter", {"s3_staging_dir": "s3://b/p", "job_role": "arn:aws:iam::1:role/r"}),
    "emr-serverless": (
        "aws.emr_serverless_adapter",
        "EMRServerlessAdapter",
        {"compute_resource": "a", "s3_staging_dir": "s3://b/p", "execution_role_arn": "arn:aws:iam::1:role/r"},
    ),
    "athena-spark": (
        "aws.athena_spark_adapter",
        "AthenaSparkAdapter",
        {"compute_resource": "wg", "s3_staging_dir": "s3://b/p"},
    ),
    "dataproc": ("gcp.dataproc_adapter", "DataprocAdapter", {"project_id": "p", "gcs_staging_dir": "gs://b/d"}),
    "dataproc-serverless": (
        "gcp.dataproc_serverless_adapter",
        "DataprocServerlessAdapter",
        {"project_id": "p", "gcs_staging_dir": "gs://b/d"},
    ),
    "fabric-spark": (
        "azure.fabric_spark_adapter",
        "FabricSparkAdapter",
        {"workspace_id": "w", "lakehouse_id": "l"},
    ),
    "synapse-spark": (
        "azure.synapse_spark_adapter",
        "SynapseSparkAdapter",
        {"workspace_name": "w", "compute_resource": "pool", "storage_account": "sa", "storage_container": "c"},
    ),
}


def _managed_spark_adapter(platform):
    import importlib

    module_name, class_name, arguments = CLOUD_SPARK[platform]
    module = importlib.import_module(f"benchbox.platforms.{module_name}")
    flags = {name: True for name in vars(module) if name.endswith("_AVAILABLE")}
    stand_ins = {
        name: MagicMock()
        for name in ("CloudSparkStaging", "DefaultAzureCredential", "boto3", "storage", "dataproc_v1")
        if hasattr(module, name)
    }
    checks = {"check_platform_dependencies": MagicMock(return_value=(True, []))}
    if not hasattr(module, "check_platform_dependencies"):
        checks = {}
    with patch.multiple(module, **flags, **stand_ins, **checks):
        return getattr(module, class_name)(**arguments)


@pytest.mark.parametrize("platform", sorted(CLOUD_SPARK))
def test_managed_spark_adapters_accept_the_default_data(datasets, platform):
    from benchbox.platforms.base.cloud_spark.staging import resolve_table_source_files

    adapter = _managed_spark_adapter(platform)
    adapter.requested_table_format = "parquet"
    benchmark = _generate(datasets.root / "tpch_sf001", platform=platform)
    staged = {}

    def stage(tables, source_dir, *, file_format=None, data_files=None, **_kwargs):
        for table in tables:
            staged[table] = resolve_table_source_files(source_dir, table, file_format)
        return {table: f"s3://b/{table}/" for table in tables}

    adapter._staging = MagicMock()
    adapter._staging.stage_dataset.side_effect = stage
    rows = dict.fromkeys(("customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"), 1)
    with (
        patch.object(adapter, "register_spark_tables", return_value={}),
        patch.object(adapter, "_count_registered_tables", return_value=rows),
    ):
        stats, _, _ = adapter.load_data(benchmark, MagicMock(), Path(benchmark.output_dir))

    assert stats == rows
    assert set(staged) == set(rows)
    assert {path.suffix for paths in staged.values() for path in paths} == {".parquet"}


def test_dataframe_conversions_use_the_native_layout(tmp_path):
    from decimal import Decimal

    from benchbox.core.dataframe.data_loader import DataCache, DataFormat, FormatConverter

    source = tmp_path / "amounts.csv"
    source.write_text("".join(f"{index},1.25\n" for index in range(130_000)))

    FormatConverter.convert_csv_to_parquet(
        source,
        tmp_path / "amounts.parquet",
        column_names=["id", "amount"],
        delimiter=",",
        column_types={"id": "int64", "amount": "decimal128(15, 2)"},
    )

    converted = pq.ParquetFile(tmp_path / "amounts.parquet")
    assert [converted.metadata.row_group(i).num_rows for i in range(converted.num_row_groups)] == [122_880, 7_120]
    assert converted.schema.column(1).physical_type == "INT64"
    assert converted.read().column("amount")[0].as_py() == Decimal("1.25")
    assert "rg122880-decimal-int" in str(DataCache(tmp_path).get_cache_path("tpch", SCALE, DataFormat.PARQUET))


@pytest.mark.usefixtures("sufficient_dataframe_memory")
@pytest.mark.parametrize("platform", ["datafusion", "polars-df"])
def test_an_mcp_run_reads_native_parquet_by_default(tmp_path, monkeypatch, platform):
    import json

    from benchbox.mcp.tools import benchmark as benchmark_tools

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))

    benchmark_tools._run_benchmark_impl(
        benchmark_tools.MCPRunRequest(
            platform=platform,
            benchmark="tpch",
            scale_factor=SCALE,
            queries="6",
            phases="load,power",
            results_dir=tmp_path / "results",
            anonymize=False,
        )
    )

    [exported] = (tmp_path / "results").glob("*.json")
    lineitem = json.loads(exported.read_text(encoding="utf-8"))["config"]["queried_file_layout"]["lineitem"]
    assert (lineitem["format"], lineitem["writer"]) == ("parquet", NATIVE_WRITER.decode())
    assert list((tmp_path / "runs").rglob("tpch_sf001__format_parquet/lineitem.parquet"))


def test_compare_reads_a_real_text_run_against_a_parquet_run(tmp_path, monkeypatch):
    import json

    from click.testing import CliRunner

    from benchbox.cli.main import cli

    monkeypatch.chdir(tmp_path)
    results = []
    for name, extra in (("text", ["--table-format", "text"]), ("native", [])):
        monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / name))
        command = ["run", "--platform", "datafusion", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"]
        run = CliRunner().invoke(cli, [*command, "--queries", "6", "--phases", "load,power", *extra])
        assert run.exit_code == 0, run.output
        [exported] = [path for path in (tmp_path / name).rglob("*.json") if path.parent.name == "results"]
        results.append(str(exported))

    compared = CliRunner().invoke(cli, ["compare", *results, "--format", "json"])

    assert compared.exit_code == 0, compared.output
    outcome = json.loads(compared.stdout)["generation_compatibility"]
    assert outcome["status"] == "compatible", outcome
    assert "input text against Parquet" in outcome["warning"]


@pytest.mark.parametrize("table_mode", ["native", "external"])
def test_coffeeshop_day_part_answers_do_not_depend_on_the_time_column_type(tmp_path, table_mode):
    duckdb = pytest.importorskip("duckdb")
    from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark

    queries = CoffeeShopBenchmark(scale_factor=SCALE).get_queries(dialect="duckdb")
    connection = duckdb.connect()
    answers = []
    for time_type in ("TIME", "VARCHAR"):
        connection.execute(
            f"CREATE OR REPLACE TABLE order_lines AS SELECT i AS order_id, 1 AS location_record_id, "
            f"DATE '2023-06-01' AS order_date, strftime(TIMESTAMP '2023-01-01' + to_hours(i), '%H:%M:%S')::{time_type} "
            "AS order_time, CAST(i AS DECIMAL(10, 2)) AS total_price FROM range(24) t(i)"
        )
        connection.execute("CREATE OR REPLACE TABLE dim_locations AS SELECT 1 AS record_id, 'South' AS region")
        answers.append(connection.execute(queries["TM1"]).fetchall())

    assert answers[0] == answers[1]
    assert [(row[0], row[1]) for row in answers[0]] == [
        ("Afternoon", 3),
        ("Evening", 11),
        ("Midday", 4),
        ("Morning", 6),
    ]


def test_generate_then_load_uses_one_dataset(tmp_path):
    from click.testing import CliRunner

    from benchbox.cli.main import cli

    command = ["run", "--platform", "datafusion", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"]
    for phases in ("generate", "load"):
        result = CliRunner().invoke(cli, [*command, "--phases", phases, "--output", str(tmp_path / "out")])
        assert result.exit_code == 0, result.output

    assert [path.parent.name for path in (tmp_path / "out").rglob("lineitem.tbl*")] == []
    assert [path.parent.name for path in (tmp_path / "out").rglob("_datagen_manifest.json")] == [
        "tpch_sf001__format_parquet"
    ]


def test_an_mcp_generate_run_reports_the_parquet_files(tmp_path, monkeypatch):
    from benchbox.mcp.tools import benchmark as benchmark_tools

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))

    response = benchmark_tools._run_benchmark_impl(
        benchmark_tools.MCPRunRequest(
            platform="datafusion",
            benchmark="tpch",
            scale_factor=SCALE,
            mode="data_only",
            results_dir=tmp_path / "results",
            anonymize=False,
        )
    )

    assert response["data_generation"]["data_path"].endswith("tpch_sf001__format_parquet")
    assert list((tmp_path / "results").rglob("tpch_sf001__format_parquet/lineitem.parquet"))
    assert not list((tmp_path / "results").rglob("*.tbl"))


@pytest.mark.parametrize(("platform", "typed"), [("datafusion", True), ("datafusion", False)])
def test_only_a_typed_compression_level_refuses_a_run(tmp_path, monkeypatch, platform, typed):
    from click.testing import CliRunner

    from benchbox.cli.main import cli

    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchbox.yaml").write_text(
        "output:\n  compression:\n    enabled: true\n    type: zstd\n    level: 9\n", encoding="utf-8"
    )
    command = ["run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"]
    command += ["--datagen-backend", "legacy", "--phases", "generate", "--output", str(tmp_path / "out")]

    result = CliRunner().invoke(cli, [*command, *(["--compression", "zstd:9"] if typed else [])])

    assert (result.exit_code != 0) is typed, result.output


def test_an_mcp_run_of_a_downloaded_benchmark_writes_only_parquet(tmp_path, monkeypatch):
    import json

    from benchbox.mcp.tools import benchmark as benchmark_tools

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))

    response = benchmark_tools._run_benchmark_impl(
        benchmark_tools.MCPRunRequest(
            platform="datafusion",
            benchmark="flightdata",
            scale_factor=SCALE,
            phases="load,power",
            results_dir=tmp_path / "results",
            anonymize=False,
        )
    )

    [exported] = (tmp_path / "results").glob("*.json")
    payload = json.loads(exported.read_text(encoding="utf-8"))
    assert payload["summary"]["queries"]["failed"] == 0, response
    layout = payload["config"]["queried_file_layout"]
    assert {table["format"] for table in layout.values()} == {"parquet"}
    assert list((tmp_path / "runs").rglob("flightdata_sf001__format_parquet/flights.parquet"))
    assert not list((tmp_path / "runs").rglob("*.csv"))


@pytest.mark.parametrize("name", sorted(get_all_benchmarks()))
def test_every_public_benchmark_accepts_generated_table_paths(name):
    public = get_public_benchmark_class(name)

    assert inspect.getattr_static(public, "tables").fset is not None
