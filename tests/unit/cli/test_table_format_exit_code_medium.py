from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize(
    "request_args",
    [
        ["--table-format", "parquet", "--compression", "bzip2"],
        ["--table-format", "parquet:snappy", "--compression", "zstd"],
        ["--table-format", "delta", "--compression", "zstd:3"],
    ],
    ids=["unsupported-codec", "conflicting-codecs", "compression-level"],
)
def test_an_invalid_table_format_request_is_a_usage_error_before_other_refusals(
    tmp_path: Path, request_args: list[str]
) -> None:
    result = CliRunner().invoke(
        cli,
        ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--official", "--non-interactive"]
        + ["--dry-run", str(tmp_path), *request_args],
    )

    assert result.exit_code == 2, result.output
