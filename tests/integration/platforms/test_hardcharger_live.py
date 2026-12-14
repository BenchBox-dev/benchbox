from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from benchbox import TPCDS, TPCH
from benchbox.core.results.result_digest import compute_result_digest
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter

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


@pytest.mark.parametrize(argnames=("suite", "count"), argvalues=[(TPCH, 22), (TPCDS, 99)])
def test_load_reuse_and_query_parity(server: Any, tmp_path: Path, suite: Any, count: int) -> None:
    benchmark = suite(scale_factor=0.01, output_dir=tmp_path, verbose=False)
    benchmark.generate_data()
    adapter = HardchargerAdapter(
        host=server.host,
        port=server.port,
        username=server.username,
        password=server.password,
        tls=False,
        allow_insecure_connection=True,
        schema=f"bench_{suite.__name__.lower()}",
    )
    adapter.benchmark = benchmark
    reference = DuckDBAdapter(database_path=":memory:")
    with closing(thing=adapter.create_connection()) as remote, closing(thing=reference.create_connection()) as local:
        adapter.create_schema(benchmark=benchmark, connection=remote)
        reference.create_schema(benchmark=benchmark, connection=local)
        counts, _, _ = adapter.load_data(benchmark=benchmark, connection=remote, data_dir=tmp_path)
        baseline, _, _ = reference.load_data(benchmark=benchmark, connection=local, data_dir=tmp_path)
        assert counts == {name.lower(): size for name, size in baseline.items()}
        repeat, _, _ = adapter.load_data(benchmark=benchmark, connection=remote, data_dir=tmp_path)
        assert repeat == counts
        info = adapter.get_platform_info(connection=remote)
        assert info["platform_name"] == "Hardcharger"
        assert info["timing_basis"] == "client_observed_chargewire"
        assert info["cluster_enabled"] is False
        assert server.password not in str(info)
        with closing(thing=adapter.new_stream_connection(connection=remote)) as stream:
            assert stream.raw is not remote.raw
            assert stream.execute(sql="SELECT current_schema()").fetchone()[0] == adapter.schema
        queries = benchmark.get_queries(dialect="duckdb")
        assert len(queries) == count
        for query_id, sql in queries.items():
            result = adapter.execute_query(connection=remote, query=sql, query_id=str(query_id))
            assert result["status"] == "SUCCESS", (query_id, result.get("error"))
            expected = local.execute(query=sql).fetchall()
            with remote.execute(sql=sql) as cursor:
                actual = cursor.fetchall()
            assert result["rows_returned"] == len(expected), query_id
            assert digest(rows=actual) == digest(rows=expected), query_id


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
