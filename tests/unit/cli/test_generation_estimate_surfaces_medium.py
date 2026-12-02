from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from tests.unit.cli.test_generation_estimate_surfaces import PRESENT

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.mark.parametrize(
    ("phases", "data", "query"),
    [("power", True, True), ("generate", True, False), ("generate,power", True, True), ("load", True, False)],
)
def test_dry_run_command_shows_only_the_estimates_for_the_phases_option(
    tmp_path: Path, phases: str, data: bool, query: bool
) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "--dry-run",
            str(tmp_path),
            "--platform",
            "duckdb",
            "--benchmark",
            "tpcds",
            "--scale",
            "1",
            "--phases",
            phases,
            "--non-interactive",
        ],
    )

    assert result.exit_code == 0, result.output
    assert (f"TPC-DS data generation{PRESENT}, scale 1:" in result.output) is data
    assert ("TPC-DS query generation, scale 1:" in result.output) is query
