from __future__ import annotations

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli

pytestmark = [pytest.mark.fast, pytest.mark.unit]


def _dry_run(tmp_path, *platform_args: str):
    return CliRunner().invoke(
        cli,
        [
            "run",
            *platform_args,
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--platform-option",
            "table_format=delta",
            "--dry-run",
            str(tmp_path),
        ],
    )


@pytest.mark.parametrize(
    "platform_args",
    [
        ("--platform", "pyspark-df"),
        ("--platform", "pyspark"),
    ],
)
def test_dataframe_mode_refuses_table_format_instead_of_ignoring_it(tmp_path, platform_args):
    result = _dry_run(tmp_path, *platform_args)

    assert result.exit_code == 1
    assert "table_format applies to SQL mode only" in " ".join(result.output.split())


@pytest.mark.parametrize(
    "platform_args",
    [
        ("--platform", "lakesail-df"),
        ("--platform", "lakesail", "--mode", "dataframe"),
        ("--platform", "lakesail", "--mode", "sql"),
    ],
)
def test_lakesail_refuses_table_format_in_every_mode(tmp_path, platform_args):
    result = _dry_run(tmp_path, *platform_args)

    assert result.exit_code == 1
    assert "Unknown platform option 'table_format'" in " ".join(result.output.split())


def test_pyspark_sql_mode_takes_table_format(tmp_path):
    result = _dry_run(tmp_path, "--platform", "pyspark", "--mode", "sql")

    assert "applies to SQL mode only" not in result.output
