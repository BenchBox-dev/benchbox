from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _SessionReached(Exception):
    pass


class _Snowflake:
    def __init__(self, exists: bool) -> None:
        self.exists = exists
        self.statements: list[str] = []
        self.rows: list[tuple[Any, ...]] = []

    def cursor(self) -> _Snowflake:
        return self

    def execute(self, sql: str, *args: Any) -> None:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.rows = []
        if self.exists and statement == "SHOW DATABASES":
            self.rows = [("2026-01-01", "DB")]
        elif self.exists and statement.startswith("SELECT table_name FROM"):
            self.rows = [("ORDERS",), ("LINEITEM",)]
        elif statement.startswith("LIST "):
            self.rows = [("s3://bucket/staging/db/orders/part.parquet",)]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows

    def fetchone(self) -> tuple[Any, ...]:
        return (1,)

    def close(self) -> None:
        return None

    def changes(self) -> list[str]:
        return [s for s in self.statements if s.split()[0] in {"DROP", "CREATE", "ALTER", "TRUNCATE", "LIST"}]


class _Benchmark:
    scale_factor = 0.01

    def __init__(self, output_dir: Path | str, tables: dict[str, Any]) -> None:
        self.output_dir = output_dir
        self.tables = tables

    def get_schema(self) -> dict[str, Any]:
        return {name: {"columns": [{"name": "key", "type": "BIGINT"}]} for name in self.tables}


def _write(directory: Path, name: str) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"1|\n")
    return path


def _adapter(server: _Snowflake, state: str) -> SnowflakeAdapter:
    with patch("benchbox.platforms.snowflake.check_platform_dependencies", return_value=(True, [])):
        adapter = SnowflakeAdapter(
            account="acct",
            username="user",
            password="pw",
            compute_resource="WH",
            database="DB",
            schema="PUBLIC",
            staging_root="s3://bucket/staging",
            table_mode="external",
            force_recreate=state == "forced",
        )
    adapter._create_admin_connection = lambda **_: server
    adapter._connect_params = Mock(side_effect=_SessionReached)
    adapter._validate_database_compatibility = lambda **_: SimpleNamespace(
        is_valid=False, can_reuse=False, issues=["Scale factor differs"], warnings=[]
    )
    return adapter


@pytest.mark.parametrize("state", ["first", "rerun", "forced"])
@pytest.mark.parametrize(
    ("files", "source_format"),
    [
        (["orders.tbl"], "tbl"),
        (["orders.tbl.gz"], "tbl"),
        (["orders.tbl.zst"], "tbl"),
        (["orders.tbl.1"], "tbl"),
        (["orders.dat"], "tbl"),
        (["orders.csv"], "csv"),
        (["orders.parquet", "orders.tbl"], "tbl"),
    ],
    ids=["tbl", "gzip", "zstd", "shard", "dat", "csv", "mixed"],
)
def test_external_mode_refuses_text_files_before_changing_anything(
    tmp_path: Path, state: str, files: list[str], source_format: str
) -> None:
    server = _Snowflake(exists=state != "first")
    tables = {
        "lineitem": _write(tmp_path, "lineitem.parquet"),
        "orders": [_write(tmp_path, name) for name in files],
    }

    with pytest.raises(Exception) as failure:
        _adapter(server, state).run_enhanced_benchmark(_Benchmark(tmp_path, tables))

    message = str(failure.value)
    assert f"cannot read the {source_format} source" in message
    assert "table 'orders'" in message
    assert "--table-format parquet" in message
    assert server.changes() == []


@pytest.mark.parametrize("layout", ["folder", "cloud-output"])
def test_external_mode_refuses_text_files_listed_as_a_folder_or_only_in_cloud_storage(
    tmp_path: Path, layout: str
) -> None:
    server = _Snowflake(exists=True)
    if layout == "folder":
        _write(tmp_path, "orders/part.tbl")
        benchmark = _Benchmark(tmp_path, {"orders": tmp_path / "orders"})
    else:
        benchmark = _Benchmark("s3://bucket/data", {"orders": "s3://bucket/data/orders.tbl"})

    with pytest.raises(Exception, match="--table-format parquet"):
        _adapter(server, "forced").run_enhanced_benchmark(benchmark)

    assert server.changes() == []


@pytest.mark.parametrize(
    "files",
    [
        ["orders.parquet"],
        ["orders/o_year=1998/part.parquet", "orders/_SUCCESS"],
        ["orders/_delta_log/0.json", "orders/part.parquet"],
        ["orders/metadata/v1.metadata.json", "orders/data/part.parquet"],
    ],
    ids=["parquet-file", "partitioned-folder", "delta", "iceberg"],
)
def test_external_mode_still_accepts_parquet_delta_and_iceberg(tmp_path: Path, files: list[str]) -> None:
    for name in files:
        _write(tmp_path, name)
    server = _Snowflake(exists=True)
    benchmark = _Benchmark(tmp_path, {"orders": tmp_path / files[0].split("/")[0]})

    with pytest.raises(_SessionReached):
        _adapter(server, "forced").run_enhanced_benchmark(benchmark)

    assert any(statement.startswith("DROP ") for statement in server.statements)
