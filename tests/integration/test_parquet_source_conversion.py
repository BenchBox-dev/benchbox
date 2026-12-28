from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from tests.integration._cli_e2e_utils import run_cli_command
from tests.integration.test_ducklake_integration import _skip_unless_extensions

pytest.importorskip("benchbox_datagen")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


@pytest.mark.parametrize(
    ("name", "table_format"), [("tpch", "ducklake"), ("tpch", "vortex"), ("vector_search", "ducklake")]
)
def test_tables_converted_from_parquet_keep_every_row(tmp_path: Path, name: str, table_format: str) -> None:
    _skip_unless_extensions(table_format)
    dataset = tmp_path / f"{name}_sf001"
    generate = ["datagen", "--benchmark", name, "--scale", "0.01", "--format", "parquet", "--output", str(dataset)]
    convert = ["convert", "--input", str(dataset), "--format", table_format, "--benchmark", name]
    for command in (generate, convert):
        result = run_cli_command(command)
        assert result.returncode == 0, result.stdout + result.stderr

    tables = json.loads((dataset / MANIFEST_FILENAME).read_text(encoding="utf-8"))["tables"]
    connection = duckdb.connect()
    try:
        connection.execute(f"LOAD {table_format}")
        for table, data in tables.items():
            source = [str(dataset / entry["path"]) for entry in data["formats"]["parquet"]]
            target = dataset / data["formats"][table_format][0]["path"]
            relation = f"read_vortex('{target}')"
            if table_format == "ducklake":
                catalog = target / "metadata.ducklake"
                connection.execute(f"ATTACH 'ducklake:{catalog}' AS lake_{table} (DATA_PATH '{target / 'data'}')")
                relation = f"lake_{table}.main.{table}"
            expected = connection.execute(f"SELECT * FROM read_parquet({source}) ORDER BY ALL").fetchall()
            assert expected
            assert connection.execute(f"SELECT * FROM {relation} ORDER BY ALL").fetchall() == expected, table
    finally:
        connection.close()
