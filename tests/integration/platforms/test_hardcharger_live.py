from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from time import sleep
from typing import Any

import duckdb
import pytest

from benchbox import TPCDS, TPCH
from benchbox.core.results.result_digest import compute_result_digest
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import get_table_schemas_from_benchmark
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.hardcharger import (
    HardchargerAdapter,
    HardchargerExtensionUnavailable,
    HardchargerReadOnlyError,
)
from benchbox.utils.clock import mono_time
from benchbox.utils.format_converters.base import ConversionOptions

pytestmark = [pytest.mark.integration, pytest.mark.live_integration, pytest.mark.live_hardcharger]


@pytest.fixture(scope="module")
def server() -> Iterator[Any]:
    hardcharger = pytest.importorskip(modname="hardcharger", minversion="2.15.0")
    pytest.importorskip(modname="adbc_driver_hardcharger")
    with hardcharger.Server() as running:
        yield running


def digest(rows: list[tuple[Any, ...]]) -> str:
    return compute_result_digest(
        rows=[
            tuple(
                int(value) if isinstance(value, Decimal) and value.as_tuple().exponent == 0 else value for value in row
            )
            for row in rows
        ]
    )


def adapter_for(server: Any, **options: Any) -> HardchargerAdapter:
    return HardchargerAdapter(
        host=server.host,
        port=server.port,
        username=server.username,
        password=server.password,
        tls=False,
        allow_insecure_connection=True,
        **options,
    )


def assert_queries_match(adapter: HardchargerAdapter, remote: Any, local: Any, benchmark: Any, count: int) -> None:
    queries = benchmark.get_queries(dialect="hardcharger")
    assert len(queries) == count
    for query_id, sql in queries.items():
        result = adapter.execute_query(connection=remote, query=sql, query_id=str(query_id))
        assert result["status"] == "SUCCESS", (query_id, result.get("error"))
        expected = local.execute(query=sql).fetchall()
        with remote.execute(sql) as cursor:
            actual = cursor.fetchall()
        assert result["rows_returned"] == len(expected), query_id
        assert digest(rows=actual) == digest(rows=expected), query_id


@pytest.mark.parametrize(argnames=("suite", "count"), argvalues=[(TPCH, 22), (TPCDS, 99)])
def test_load_and_query_parity(server: Any, tmp_path: Path, suite: Any, count: int) -> None:
    benchmark = suite(scale_factor=0.01, output_dir=tmp_path, verbose=False)
    benchmark.generate_data()
    adapter = adapter_for(server=server, schema=f"bench_{suite.__name__.lower()}")
    adapter.benchmark = benchmark
    reference = DuckDBAdapter(database_path=":memory:")
    with closing(thing=adapter.create_connection()) as remote, closing(thing=reference.create_connection()) as local:
        assert adapter.database_was_reused is False
        adapter.create_schema(benchmark=benchmark, connection=remote)
        reference.create_schema(benchmark=benchmark, connection=local)
        counts, _, _ = adapter.load_data(benchmark=benchmark, connection=remote, data_dir=tmp_path)
        baseline, _, _ = reference.load_data(benchmark=benchmark, connection=local, data_dir=tmp_path)
        assert counts == {name.lower(): size for name, size in baseline.items()}
        for table in counts:
            rows = [
                digest(rows=connection.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall())
                for connection in (remote, local)
            ]
            assert rows[0] == rows[1], table
        with pytest.raises(expected_exception=RuntimeError, match="already has benchmark tables"):
            adapter.create_schema(benchmark=benchmark, connection=remote)
        info = adapter.get_platform_info(connection=remote)
        assert info["platform_name"] == "Hardcharger"
        assert info["timing_basis"] == "client_observed_chargewire"
        assert info["cluster_enabled"] is False
        assert server.password not in str(info)
        with closing(thing=adapter.new_stream_connection(connection=remote)) as stream:
            assert stream.session_id != remote.session_id
            assert stream.execute("SELECT current_schema()").fetchone()[0] == adapter.schema
        assert_queries_match(adapter=adapter, remote=remote, local=local, benchmark=benchmark, count=count)


def test_catalog_spelling_cannot_hide_an_unowned_table(tmp_path: Path) -> None:
    from types import SimpleNamespace

    hardcharger = pytest.importorskip(modname="hardcharger", minversion="2.15.0")
    pytest.importorskip(modname="adbc_driver_hardcharger")
    source = tmp_path / "orders.tbl"
    source.write_text("4|\n", encoding="utf-8")
    workload = SimpleNamespace(tables={"orders": source}, get_schema=lambda: {"orders": {}})
    with hardcharger.Server(database=tmp_path / "Sales.duckdb") as running:
        adapter = adapter_for(server=running, catalog="sales")
        with closing(thing=adapter.create_connection()) as connection:
            connection.execute("CREATE TABLE orders (id INTEGER)").close()
            connection.commit()
            with pytest.raises(RuntimeError, match="orders"):
                adapter.load_data(workload, connection, tmp_path)
            assert connection.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


def test_reuse_rebuild_and_read_only_server(tmp_path: Path) -> None:
    hardcharger = pytest.importorskip(modname="hardcharger", minversion="2.15.0")
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "data", verbose=False)
    benchmark.generate_data()
    database = tmp_path / "bench.duckdb"
    with hardcharger.Server(database=database) as running:
        adapter = adapter_for(server=running, schema="bench")
        for reused in (False, True):
            assert adapter.run_benchmark(benchmark=benchmark).successful_queries == 22
            assert adapter.database_was_reused is reused
        with closing(thing=adapter.new_stream_connection(connection=None)) as connection:
            connection.execute("DELETE FROM nation WHERE n_nationkey = 0").close()
        with pytest.raises(expected_exception=RuntimeError, match=r"already has benchmark tables.*nation: 24"):
            adapter.run_benchmark(benchmark=benchmark)
        rebuilt = adapter_for(server=running, schema="bench", force_recreate=True)
        assert rebuilt.run_benchmark(benchmark=benchmark).successful_queries == 22
        assert rebuilt.database_was_reused is False
    preloaded = TPCH(scale_factor=0.01, output_dir=tmp_path / "absent", verbose=False)
    with hardcharger.Server(database=database, extra_args=["--read-only"]) as running:
        with pytest.raises(expected_exception=HardchargerReadOnlyError, match="force_recreate needs a writable"):
            adapter_for(server=running, schema="bench", force_recreate=True).create_connection()
        for source, options in ((benchmark, {}), (preloaded, {"allow_unverified_reuse": True})):
            adapter = adapter_for(server=running, schema="bench", **options)
            assert adapter.run_benchmark(benchmark=source).successful_queries == 22
            assert adapter.database_was_reused is True


def test_query_timeout_is_enforced_by_the_server(server: Any) -> None:
    adapter = adapter_for(server=server, query_timeout=1)
    with closing(thing=adapter.create_connection()) as connection:
        slow = "SELECT count(*) FROM range(10000000) a, range(10000000) b WHERE hash(a.range, b.range) % 7 = 3"
        result = adapter.execute_query(connection=connection, query=slow, query_id="slow")
        assert result["status"] == "FAILED"
        assert "timeout" in result["error"].lower() or "timed out" in result["error"].lower(), result["error"]
        assert adapter.execute_query(connection=connection, query="SELECT 42", query_id="next")["status"] == "SUCCESS"


def test_hardcharger_cli(server: Any, tmp_path: Path) -> None:
    env = {
        **os.environ,
        "BENCHBOX_OUTPUT_DIR": str(tmp_path),
        "HARDCHARGER_USERNAME": server.username,
        "HARDCHARGER_PASSWORD": server.password,
    }
    env.pop("HARDCHARGER_AUTH_TOKEN", None)
    completed = subprocess.run(
        args=[
            sys.executable,
            "-c",
            "from benchbox.cli.app import main; main()",
            "run",
            "--platform",
            "hardcharger",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--non-interactive",
            "--phases",
            "generate,load,power",
            "--platform-option",
            f"port={server.port}",
            "--platform-option",
            f"host={server.host}",
            "--platform-option",
            "schema=live_cli",
            "--platform-option",
            "tls=false",
            "--platform-option",
            "allow_insecure_connection=true",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    artifact = next((tmp_path / "results").glob(pattern="tpch_sf001_hardcharger_sql_*.json"))
    raw = artifact.read_text(encoding="utf-8")
    assert server.password not in raw + completed.stdout + completed.stderr
    payload = json.loads(s=raw)
    assert payload["summary"]["queries"]["failed"] == 0
    assert payload["summary"]["queries"]["passed"] >= 22
    assert payload["platform"]["name"] == "Hardcharger"
    assert "client_observed_chargewire" in raw
    assert '"cluster_enabled"' in raw
    assert re.search(r'"engine_name":\s*"Hardcharger Engine"', raw)
    assert re.search(r'"duckdb_base_version":\s*"2\.', raw)


def test_execution_engine_off_runs_on_the_connected_node(server: Any, tmp_path: Path) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path, verbose=False)
    benchmark.generate_data()
    adapter = adapter_for(server=server, schema="bench_engine_off", execution_engine="off")
    result = adapter.run_benchmark(benchmark=benchmark, query_subset=["1"])
    assert result.successful_queries == 1
    with closing(thing=adapter.create_connection()) as connection:
        info = adapter.get_platform_info(connection=connection)
        assert info["distribution"] == adapter._get_platform_metadata(connection=connection)["distribution"] == "off"
        engine = info["execution_engine"]
        assert (engine["requested"], engine["applied"], engine["applied_class"]) == ("off", "off", "standard")
        assert adapter.execute_query(connection=connection, query="SELECT 1", query_id="probe")["status"] == "SUCCESS"
        with connection.execute(
            "SELECT session_value FROM hardcharger_settings() WHERE name = 'hardcharger.distribution'"
        ) as cursor:
            assert cursor.fetchone()[0] == "off"


def test_distribution_uses_session_override(server: Any) -> None:
    adapter = adapter_for(server=server, session_settings="hardcharger.distribution=off")
    with closing(thing=adapter.create_connection()) as connection:
        assert adapter.get_platform_info(connection=connection)["distribution"] == "off"
        assert adapter._get_platform_metadata(connection=connection)["distribution"] == "off"


def test_explain_analyze_plans_parse(server: Any) -> None:
    adapter = adapter_for(server=server, schema="bench_explain", analyze_plans=True)
    parser = adapter.get_query_plan_parser()
    with closing(thing=adapter.create_connection()) as connection:
        connection.execute("CREATE TABLE plan_probe (a INTEGER)").close()
        connection.execute("INSERT INTO plan_probe SELECT range FROM range(100)").close()
        analyzed = adapter.get_query_plan(
            connection=connection, query="SELECT a % 3, count(*) FROM plan_probe GROUP BY 1"
        )
        assert analyzed is not None
        assert parser.parse_explain_output("select", analyzed) is not None
        assert '"intermediate_rows": 3' in analyzed
        write = "INSERT INTO plan_probe VALUES (101)"
        static = adapter.get_query_plan(connection=connection, query=write)
        assert static is not None
        assert '"intermediate_rows"' not in static
        assert connection.execute("SELECT count(*) FROM plan_probe").fetchone()[0] == 100


TABLE_FORMAT_COMBINATIONS = [
    ("parquet", "native"),
    ("parquet", "external"),
    ("delta", "native"),
    ("delta", "external"),
    ("iceberg", "native"),
    ("iceberg", "external"),
    ("ducklake", "native"),
    ("ducklake", "external"),
]


@contextmanager
def skip_when_server_lacks_extension() -> Iterator[None]:
    try:
        yield
    except Exception as failure:
        cause: BaseException | None = failure
        while cause is not None and not isinstance(cause, HardchargerExtensionUnavailable):
            cause = cause.__cause__ or cause.__context__
        if cause is None:
            raise
        message = f"The Hardcharger server does not provide the extension this combination needs: {cause}"
        if os.environ.get("BENCHBOX_REQUIRE_LIVE_HARDCHARGER") == "1":
            pytest.fail(message)
        pytest.skip(message)


def use_converted_tables(benchmark: Any, output_dir: Path, table_format: str) -> None:
    results = FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=output_dir / "_datagen_manifest.json",
        output_dir=output_dir,
        target_format=table_format,
        schemas=get_table_schemas_from_benchmark(benchmark),
        options=ConversionOptions(compression="snappy", merge_shards=True, validate_row_count=True),
    )
    benchmark._impl.tables = {name.lower(): list(result.output_files) for name, result in results.items()}


def adapter_over(server: Any, schema: str, table_format: str, table_mode: str, **options: Any) -> HardchargerAdapter:
    adapter = adapter_for(server=server, schema=schema, **options)
    adapter.table_mode = table_mode
    adapter.requested_table_format = table_format
    return adapter


def populate(adapter: HardchargerAdapter, benchmark: Any, connection: Any, data_dir: Path) -> dict[str, int]:
    adapter.benchmark = benchmark
    if adapter.table_mode == "external":
        counts, _, _ = adapter.create_external_tables(benchmark=benchmark, connection=connection, data_dir=data_dir)
    else:
        adapter.create_schema(benchmark=benchmark, connection=connection)
        counts, _, _ = adapter.load_data(benchmark=benchmark, connection=connection, data_dir=data_dir)
    return counts


@pytest.mark.parametrize(
    argnames=("table_format", "table_mode"),
    argvalues=TABLE_FORMAT_COMBINATIONS,
    ids=[f"{table_format}-{table_mode}" for table_format, table_mode in TABLE_FORMAT_COMBINATIONS],
)
def test_table_format_query_parity(server: Any, tmp_path: Path, table_format: str, table_mode: str) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path, verbose=False)
    benchmark.generate_data()
    reference = DuckDBAdapter(database_path=":memory:")
    with closing(thing=reference.create_connection()) as local:
        reference.create_schema(benchmark=benchmark, connection=local)
        baseline, _, _ = reference.load_data(benchmark=benchmark, connection=local, data_dir=tmp_path)
        use_converted_tables(benchmark=benchmark, output_dir=tmp_path, table_format=table_format)
        adapter = adapter_over(
            server=server, schema=f"bench_{table_format}_{table_mode}", table_format=table_format, table_mode=table_mode
        )
        with closing(thing=adapter.create_connection()) as remote:
            with skip_when_server_lacks_extension():
                counts = populate(adapter=adapter, benchmark=benchmark, connection=remote, data_dir=tmp_path)
            assert counts == {name.lower(): size for name, size in baseline.items()}
            if table_mode == "external":
                assert adapter.external_format == table_format
                relations = adapter._rows(
                    connection=remote,
                    sql="SELECT lower(table_name), table_type FROM information_schema.tables "
                    "WHERE table_catalog = current_database() AND table_schema = current_schema()",
                )
                assert dict(relations) == dict.fromkeys(counts, "VIEW")
            assert_queries_match(adapter=adapter, remote=remote, local=local, benchmark=benchmark, count=22)
            with closing(thing=adapter.new_stream_connection(connection=remote)) as stream:
                assert stream.execute("SELECT count(*) FROM nation").fetchone()[0] == counts["nation"]


@pytest.fixture(scope="module")
def cluster() -> Iterator[Any]:
    hardcharger = pytest.importorskip(modname="hardcharger", minversion="2.15.0")
    pytest.importorskip(modname="adbc_driver_hardcharger")
    with hardcharger.Server(extra_args=["--local-cluster", "3"], startup_timeout=180) as running:
        deadline = mono_time() + 120
        alive = 0
        while alive < 3 and mono_time() < deadline:
            with closing(thing=running.connect()) as connection, connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM hardcharger_cluster_members() WHERE alive")
                alive = cursor.fetchone()[0]
            if alive < 3:
                sleep(1)
        assert alive >= 3, f"only {alive} of 3 local cluster nodes are alive"
        yield running


def first_query(benchmark: Any) -> tuple[str, str]:
    query_id, sql = next(iter(benchmark.get_queries(dialect="hardcharger").items()))
    return str(query_id), sql


@pytest.mark.live_hardcharger_cluster
def test_force_distribution_runs_tpch_over_a_ducklake_every_node_attaches(cluster: Any, tmp_path: Path) -> None:
    with closing(thing=cluster.connect()) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT * FROM hardcharger_local_cluster_sample('0.01')")
        cursor.fetchall()
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path, verbose=False)
    forced = adapter_for(
        server=cluster, catalog="tpch_sf0_01", schema="main", allow_unverified_reuse=True, execution_engine="force"
    )
    forced.benchmark = benchmark
    reference = duckdb.connect()
    reference.execute("CALL dbgen(sf = 0.01)")
    with closing(thing=forced.create_connection()) as remote, closing(thing=reference) as local:
        assert forced.check_benchmark_tables_exist() is True
        assert forced.get_platform_info(connection=remote)["cluster_enabled"] is True
        assert_queries_match(adapter=forced, remote=remote, local=local, benchmark=benchmark, count=22)


@pytest.mark.live_hardcharger_cluster
@pytest.mark.parametrize(argnames=("table_format", "table_mode"), argvalues=[(None, "native"), ("parquet", "external")])
def test_force_distribution_refuses_tables_only_the_coordinator_sees(
    cluster: Any, tmp_path: Path, table_format: str | None, table_mode: str
) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path, verbose=False)
    benchmark.generate_data()
    schema = f"bench_cluster_{table_mode}"
    if table_format:
        use_converted_tables(benchmark=benchmark, output_dir=tmp_path, table_format=table_format)
        loader = adapter_over(server=cluster, schema=schema, table_format=table_format, table_mode=table_mode)
    else:
        loader = adapter_for(server=cluster, schema=schema)
    with closing(thing=loader.create_connection()) as connection:
        populate(adapter=loader, benchmark=benchmark, connection=connection, data_dir=tmp_path)
    forced = adapter_for(server=cluster, schema=schema, execution_engine="force")
    with closing(thing=forced.create_connection()) as connection:
        query_id, sql = first_query(benchmark=benchmark)
        result = forced.execute_query(connection=connection, query=sql, query_id=query_id)
        assert result["status"] == "FAILED"
        assert re.search(r"can't be distributed", result["error"]), result["error"]
        assert "fewer than two nodes" not in result["error"], result["error"]
