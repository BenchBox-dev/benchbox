from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from benchbox.cli import run_interactive
from benchbox.cli.main import cli
from benchbox.core.tpcdi import run_gate
from benchbox.core.tpcdi.platform_profile import admitted_keys, tpcdi_profiles

pytestmark = [pytest.mark.unit, pytest.mark.fast]

README = Path(__file__).resolve().parents[4] / "README.md"
README_ROW = re.compile(r"^\s*\| [^|]+ \| `([a-z-]+)(?: --mode ([a-z]+))?` \| ([v\d.-]+) \| (\d+) \|$", re.MULTILINE)
WARNING = "has passed up to scale factor 3"


def _readme_rows() -> dict[tuple[str, str], tuple[str, float]]:
    return {
        run_gate.tpcdi_selector(selector, mode or None): (version, float(limit))
        for selector, mode, version, limit in README_ROW.findall(README.read_text(encoding="utf-8"))
    }


@pytest.fixture
def limit_of_3(monkeypatch):
    real = run_gate.profile_for

    def limited(platform, execution_mode="sql"):
        profile = real(platform, execution_mode)
        return profile and dataclasses.replace(profile, largest_scale_passed=3)

    monkeypatch.setattr(run_gate, "profile_for", limited)


def test_every_supported_engine_and_mode_has_a_passed_scale_and_a_matching_readme_row():
    supported = {
        key: (tpcdi_profiles()[key].qualified_version, tpcdi_profiles()[key].largest_scale_passed)
        for key in admitted_keys()
    }

    assert all(limit is not None for _, limit in supported.values())
    assert _readme_rows() == supported


@pytest.mark.parametrize(
    "selector",
    [
        "duckdb",
        "datafusion",
        "clickhouse-local",
        "clickhouse",
        "clickhouse:local",
        "polars-df",
        "datafusion-df",
        "postgresql",
    ],
)
def test_warns_only_above_the_passed_scale(limit_of_3, selector):
    assert run_gate.scale_limit_warning("tpcdi", 3, selector) is None
    assert run_gate.scale_limit_warning("tpcdi", 0.01, selector) is None
    assert WARNING in run_gate.scale_limit_warning("tpcdi", 5, selector)


def test_other_benchmarks_and_unsupported_modes_are_silent(limit_of_3):
    assert run_gate.scale_limit_warning("tpch", 100, "duckdb") is None
    assert run_gate.scale_limit_warning("tpcdi", 100, "duckdb", "dataframe") is None
    assert run_gate.scale_limit_warning("tpcdi", 100, None) is None


def test_cli_dry_run_warns_at_the_default_scale_and_still_runs(limit_of_3, tmp_path):
    arguments = ["run", "--platform", "duckdb", "--benchmark", "tpcdi", "--non-interactive", "--dry-run", str(tmp_path)]

    result = CliRunner().invoke(cli, arguments)

    assert result.exit_code == 0, result.output
    assert WARNING in " ".join(result.output.split())


@pytest.mark.parametrize("flag", ["dry_run", "validate_only"])
@pytest.mark.parametrize(("scale_factor", "warned"), [(5, True), (3, False)])
def test_mcp_warns_like_the_cli(limit_of_3, tmp_path, flag, scale_factor, warned):
    pytest.importorskip("mcp")
    from benchbox.mcp import create_server
    from tests.unit.mcp.public_api import call_tool

    server = create_server(results_dir=tmp_path, charts_dir=tmp_path)

    response = call_tool(
        server, "run_benchmark", platform="duckdb", benchmark="tpcdi", scale_factor=scale_factor, **{flag: True}
    )

    assert not response.get("error"), response
    assert any(WARNING in warning for warning in response.get("warnings", [])) is warned


@pytest.mark.parametrize(("scale_factor", "warned"), [(5, True), (3, False)])
def test_interactive_setup_warns_once_the_platform_is_known(limit_of_3, monkeypatch, scale_factor, warned):
    plan = MagicMock(scale=scale_factor, resolved_mode="sql", queries=None, seed=None, data_organization=None)
    plan.dataframe_tuning_config = None
    monkeypatch.setattr(run_interactive, "_current_run_request", lambda state: None)
    monkeypatch.setattr(run_interactive, "_capture_resolved_run_plan", lambda state: plan)
    state = MagicMock(phases_to_run=["load", "power"], compression_cli_set=True)
    state.benchmark_config.name = "tpcdi"
    state.database_config.type = "duckdb"

    printed = MagicMock()
    monkeypatch.setattr(run_interactive, "console", printed)

    run_interactive._finalize_normal_interactive_plan(state)

    assert any(WARNING in str(call) for call in printed.print.call_args_list) is warned
