from __future__ import annotations

import pytest

from benchbox.core.benchmark_registry import get_all_benchmarks
from benchbox.core.default_format import refuse_unscannable_external_text, with_default_table_format
from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.core.run_service import RunRefusedError
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.platforms.base.format_capabilities import get_supported_formats, normalize_platform_key

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SQL_PARQUET = {
    "datafusion",
    "motherduck",
    "glue",
    "emr-serverless",
    "athena-spark",
    "dataproc",
    "dataproc-serverless",
    "fabric-spark",
    "synapse-spark",
}
DATAFRAME_PARQUET = {"datafusion", "polars", "pandas", "dask", "pyspark", "lakesail"}
WITHOUT_DEFAULT = {"tpcdi", "joinorder", "tpcds_obt", "semi_structured", "metadata_primitives"}
PLATFORMS = sorted(
    {entry.key for entry in PLATFORM_MANIFEST} | {"polars-df", "datafusion-df", "lakesail-df", "pandas-df", "dask-df"}
)


def _config(benchmark: str = "tpch", **options) -> BenchmarkConfig:
    return BenchmarkConfig(name=benchmark, display_name=benchmark, scale_factor=0.01, options=options)


def _chosen(platform: str, config: BenchmarkConfig, **kwargs) -> str | None:
    return (with_default_table_format(config, platform, **kwargs).options or {}).get("table_format")


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("mode", ["sql", "dataframe"])
def test_every_platform_and_benchmark_pair_gets_the_expected_format(platform, mode):
    expected_platforms = SQL_PARQUET if mode == "sql" else DATAFRAME_PARQUET
    key = normalize_platform_key(platform)
    for benchmark in get_all_benchmarks():
        expected = "parquet" if key in expected_platforms and benchmark not in WITHOUT_DEFAULT else None
        assert _chosen(platform, _config(benchmark), mode=mode) == expected, benchmark
        assert _chosen(platform, _config(benchmark, table_format="parquet"), mode=mode) == "parquet", benchmark
        assert _chosen(platform, _config(benchmark, table_format="text"), mode=mode) is None, benchmark


@pytest.mark.parametrize(
    ("platform", "name", "message"),
    [
        ("trino", "tpch", "cannot read text files"),
        ("snowflake", "tpch", "cannot read text files"),
        ("datafusion", "clickbench", "null marker"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_external_text_that_cannot_be_read_is_refused_before_generation(tmp_path, platform, name, message, dry_run):
    config = _config(name, table_mode="external", table_format="text")
    database = DatabaseConfig(type=platform, name=platform)

    with pytest.raises(RunRefusedError, match=message):
        if dry_run:
            DryRunExecutor(output_dir=tmp_path).execute_dry_run(config, None, database)
        else:
            run_benchmark_lifecycle(config, database, None, output_root=str(tmp_path))

    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("platform", ["duckdb", "datafusion", "polars", "motherduck"])
def test_external_text_is_kept_where_it_can_be_read(platform):
    config = _config(table_mode="external", table_format="text")

    assert refuse_unscannable_external_text(config, platform, mode="sql") is None


def test_external_text_is_ignored_when_existing_tables_are_attached():
    config = _config(table_mode="external", table_format="text")

    assert refuse_unscannable_external_text(config, "redshift", mode="sql") is None
    with pytest.raises(RunRefusedError, match="cannot read text files"):
        refuse_unscannable_external_text(
            config, "redshift", mode="sql", platform_config={"external_table_action": "create"}
        )


@pytest.mark.parametrize("platform", ["datafusion", "duckdb", "glue"])
def test_an_explicit_table_format_is_kept(platform):
    assert _chosen(platform, _config(table_format="delta")) == "delta"


@pytest.mark.parametrize("text", ["text", "tbl", "csv"])
def test_explicit_text_turns_the_default_off(text):
    config = _config(table_format=text, table_format_compression="zstd")

    resolved = with_default_table_format(config, "datafusion")

    assert "table_format" not in resolved.options
    assert "table_format_compression" not in resolved.options
    assert config.options["table_format"] == text


def test_the_callers_config_is_not_changed():
    config = _config()

    assert _chosen("datafusion", config) == "parquet"
    assert config.options == {}


@pytest.mark.parametrize("platform", ["duckdb", "datafusion", "snowflake", "trino", "athena"])
def test_external_runs_that_read_generated_files_use_parquet(platform):
    assert _chosen(platform, _config(table_mode="external")) == "parquet"


def test_external_runs_that_attach_existing_tables_get_no_format():
    config = _config(table_mode="external")

    assert _chosen("redshift", config) is None
    assert _chosen("redshift", config, platform_config={"external_table_action": "create"}) == "parquet"


@pytest.mark.parametrize("platform", ["sqlite", "datafusion", "polars", "pandas", "dask", "cudf"])
def test_native_runs_outside_the_default_list_stay_on_text(platform):
    expected = "parquet" if platform == "datafusion" else None

    assert _chosen(platform, _config()) == expected


def test_prefer_parquet_off_keeps_text_for_dataframes():
    assert _chosen("polars", _config(prefer_parquet=False), mode="dataframe") is None


@pytest.mark.parametrize(("output_format", "expected"), [("delta", None), ("text", None), ("parquet", "parquet")])
def test_a_file_layout_that_writes_another_format_is_left_alone(output_format, expected):
    config = _config(data_organization={"output_format": output_format})

    assert _chosen("datafusion", config) == expected


@pytest.mark.parametrize(
    ("compression", "codec"),
    [({}, "zstd"), ({"compress_data": True, "compression_type": "gzip"}, "gzip")],
)
def test_the_requested_compression_becomes_the_parquet_codec(compression, codec):
    config = _config().model_copy(update=compression)

    assert with_default_table_format(config, "datafusion").options["table_format_compression"] == codec


@pytest.mark.parametrize(
    "compression",
    [
        {"compress_data": True, "compression_type": "zstd", "compression_level": 9},
        {"compress_data": True, "compression_type": "bzip2"},
    ],
)
def test_compression_parquet_cannot_apply_is_refused(compression):
    config = _config(compression_typed=True).model_copy(update=compression)

    with pytest.raises(RunRefusedError, match="--table-format text"):
        with_default_table_format(config, "datafusion")


@pytest.mark.parametrize(
    ("compression", "codec"),
    [
        ({"compress_data": True, "compression_type": "gzip", "compression_level": 9}, "gzip"),
        ({"compress_data": True, "compression_type": "bzip2"}, "zstd"),
    ],
)
def test_compression_that_was_not_typed_never_refuses_a_run(compression, codec):
    config = _config().model_copy(update=compression)

    assert with_default_table_format(config, "datafusion").options["table_format_compression"] == codec


@pytest.mark.parametrize(
    ("platform", "expected"), [("datafusion", "parquet"), ("polars-df", "parquet"), ("duckdb", None)]
)
def test_generate_only_runs_take_the_format_of_the_requested_platform(platform, expected):
    assert _chosen(None, _config(format_target={"platform": platform})) == expected


@pytest.mark.parametrize("platform", ["polars-df", "pandas-df", "cudf-df"])
def test_dataframe_engines_accept_parquet(platform):
    assert "parquet" in get_supported_formats(platform)
