# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import pytest

from benchbox.core.platform_registry import PlatformRegistry

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.mark.parametrize("selector", ["bq", "gbq", "sqlite3", "rs", "fusion", "questdb", "snowflake"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_vector_search_refused_before_setup(selector, dry_run, tmp_path):
    from click.testing import CliRunner

    from benchbox.cli.app import cli
    from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run

    args = ["run", "--benchmark", "vector_search", "--platform", selector, "--scale", "0.1"]
    if dry_run:
        args.extend(["--dry-run", str(tmp_path)])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0
    assert "vector_search is unavailable" in result.output
    with pytest.raises(RunRefusedError, match="vector_search"):
        refuse_unsupported_run("Vector Search", platform=selector)
    refuse_unsupported_run("ssb", platform=selector)


@pytest.mark.parametrize("platform", ["duckdb", "motherduck"])
@pytest.mark.parametrize("file_format", ["csv", "parquet"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_external_vector_search_refused_before_setup(platform, file_format, dry_run, tmp_path):
    from click.testing import CliRunner

    from benchbox.cli.app import cli
    from benchbox.cli.exit_codes import ExitCode

    args = [
        "run",
        "--benchmark",
        "vector_search",
        "--platform",
        platform,
        "--table-mode",
        "external",
        "--non-interactive",
        "--output",
        str(tmp_path),
    ]
    if file_format == "parquet":
        args.extend(["--table-format", "parquet"])
    if dry_run:
        args.extend(["--dry-run", str(tmp_path)])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == ExitCode.USAGE, result.output
    assert f"vector_search is unavailable on {platform}" in result.output
    assert "--table-mode native" in result.output
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("method", ["run_benchmark", "open_loaded_database"])
def test_external_duckdb_adapter_refuses_vectors_before_open(method, tmp_path):
    from benchbox import VectorSearch
    from benchbox.core.run_service import RunRefusedError
    from benchbox.platforms.duckdb import DuckDBAdapter

    adapter = DuckDBAdapter(database_path=str(tmp_path / "external.duckdb"))
    adapter.table_mode = "external"
    with pytest.raises(RunRefusedError, match="--table-mode native"):
        getattr(adapter, method)(VectorSearch(output_dir=tmp_path))
    assert not (tmp_path / "external.duckdb").exists()


@pytest.mark.parametrize("method", ["run_benchmark", "open_loaded_database"])
def test_adapter_rejects_vector_search_before_connection(method, tmp_path):
    from benchbox import VectorSearch
    from benchbox.core.run_service import RunRefusedError
    from benchbox.platforms.sqlite import SQLiteAdapter

    with pytest.raises(RunRefusedError, match="sqlite"):
        getattr(SQLiteAdapter(), method)(VectorSearch(output_dir=tmp_path))


class TestBenchmarkCompatibility:
    def setup_method(self):

        PlatformRegistry.clear_cache()

    def test_blocked_benchmark_reports_reason(self):
        reason = PlatformRegistry.get_benchmark_block_reason("questdb", "vector_search")
        assert reason, "expected a block reason for questdb/vector_search"
        assert "VECTOR" in reason

    def test_blocked_benchmark_is_not_supported(self):
        assert not PlatformRegistry.is_benchmark_supported("questdb", "vector_search")

    def test_supported_benchmark_has_no_block_reason(self):
        assert PlatformRegistry.get_benchmark_block_reason("questdb", "tpch") is None
        assert PlatformRegistry.is_benchmark_supported("questdb", "tpch")

    def test_lakesail_ai_primitives_blocked(self):
        assert not PlatformRegistry.is_benchmark_supported("lakesail", "ai_primitives")

    def test_unsupported_map_matches_capabilities(self):
        unsupported = PlatformRegistry.get_unsupported_benchmarks("questdb")
        assert unsupported["vector_search"] == PlatformRegistry.get_benchmark_block_reason("questdb", "vector_search")

    def test_unsupported_map_is_a_copy(self):
        unsupported = PlatformRegistry.get_unsupported_benchmarks("questdb")
        unsupported["vector_search"] = "mutated"
        assert PlatformRegistry.get_benchmark_block_reason("questdb", "vector_search") != "mutated"

    def test_alias_resolves_to_canonical(self):
        canonical = PlatformRegistry.get_unsupported_benchmarks("sqlite")
        aliased = PlatformRegistry.get_unsupported_benchmarks("sqlite3")
        assert aliased == canonical

    def test_unknown_platform_is_not_gated(self):
        assert PlatformRegistry.get_unsupported_benchmarks("no_such_platform") == {}
        assert PlatformRegistry.get_benchmark_block_reason("no_such_platform", "tpch") is None
