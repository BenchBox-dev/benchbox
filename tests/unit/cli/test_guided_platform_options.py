from __future__ import annotations

import sys
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

import benchbox.cli.benchmarks as benchmarks_module
import benchbox.cli.run_interactive as interactive_module
from benchbox.cli.commands.run import run
from benchbox.cli.database import DatabaseManager
from benchbox.cli.tuning_runtime import build_baseline_unified_config
from benchbox.core.schemas import BenchmarkConfig
from tests.unit.cli.test_redshift_external_options import _Config, _Profiler, credentials

run_module = sys.modules["benchbox.cli.commands.run"]

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _guided_run(tmp_path, platform, *arguments, table_mode="native", options=None):
    terminal = SimpleNamespace(isatty=lambda: True)
    terminals = SimpleNamespace(stdin=terminal, stdout=terminal, exit=sys.exit)
    databases = DatabaseManager()
    databases.platform_manager = Mock()
    databases.platform_manager.get_enabled_platforms.return_value = [platform]
    databases.platform_manager.detect_platforms.return_value = {platform: SimpleNamespace(display_name=platform)}
    benchmarks = Mock(benchmarks={"tpch": {"display_name": "TPC-H", "num_queries": 22}})
    benchmarks.select_benchmark.return_value = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01)
    answers = {
        "prompt_table_mode": table_mode,
        "prompt_phases": ["load"],
        "prompt_query_subset": None,
        "prompt_official_mode": (False, None),
        "prompt_seed": 7,
        "prompt_force_regeneration": None,
        "prompt_validation_mode": None,
        "prompt_capture_plans": False,
        "prompt_output_location": str(tmp_path / "out"),
        "prompt_table_format": (None, None),
        "prompt_verbose_output": 0,
        "prompt_platform_options": options or {},
    }
    adapter = Mock(side_effect=RuntimeError("recorded"))
    with ExitStack() as stack:
        for module in (run_module, interactive_module):
            stack.enter_context(patch.object(module, "sys", terminals))
        for name, answer in answers.items():
            stack.enter_context(patch.object(benchmarks_module, name, return_value=answer))
        stack.enter_context(patch.object(databases, "prompt_execution_style", return_value=None))
        stack.enter_context(patch.object(databases, "_display_platform_table"))
        stack.enter_context(patch("rich.prompt.Prompt.ask", return_value="1"))
        stack.enter_context(patch.object(run_module, "DatabaseManager", return_value=databases))
        stack.enter_context(patch.object(run_module, "BenchmarkManager", return_value=benchmarks))
        stack.enter_context(patch.object(run_module, "SystemProfiler", return_value=_Profiler()))
        stack.enter_context(patch.object(interactive_module, "display_system_recommendations"))
        stack.enter_context(patch.object(interactive_module, "check_and_setup_platform_credentials", return_value=True))
        stack.enter_context(
            patch.object(interactive_module, "prompt_cloud_output_location", return_value="s3://bucket/data")
        )
        stack.enter_context(patch("benchbox.cli.onboarding.check_and_run_first_time_setup", return_value=False))
        stack.enter_context(patch("benchbox.cli.preferences.load_last_run_config", return_value=None))
        stack.enter_context(
            patch("benchbox.cli.tuning.run_tuning_wizard", return_value=build_baseline_unified_config())
        )
        stack.enter_context(patch("benchbox.cli.orchestrator.get_platform_adapter", adapter))
        preview = stack.enter_context(patch("benchbox.cli.dryrun.display_interactive_preview"))
        stack.enter_context(
            patch.object(
                run_module.Confirm, "ask", side_effect=lambda prompt, default=False: "Proceed" in str(prompt) or default
            )
        )
        result = CliRunner().invoke(
            run,
            ["--acknowledge-billable-platform", "--output", str(tmp_path / "out"), *arguments],
            obj={"config": _Config()},
        )
    assert adapter.called, result.output
    return adapter.call_args.kwargs, preview.call_args.kwargs["platform_options"]


@pytest.mark.parametrize("source", ["guided", "command-line"])
def test_redshift_table_action_reaches_the_adapter(credentials, tmp_path, source):
    credentials["external_table_action"] = "attach"
    arguments, options = ["--table-mode", "external"], {}
    if source == "guided":
        options = {"external_table_action": "create"}
    else:
        arguments += ["--platform", "redshift", "--platform-option", "external_table_action=create"]

    config, summary = _guided_run(tmp_path, "redshift", *arguments, options=options)

    assert config["external_table_action"] == "create"
    assert summary == {"external_table_action": "create"}


def test_accepted_default_keeps_the_saved_setting_and_the_summary_says_so(credentials, tmp_path):
    credentials["external_table_action"] = "create"

    config, summary = _guided_run(
        tmp_path, "redshift", "--table-mode", "external", options={"external_table_action": "attach"}
    )

    assert config["external_table_action"] == "create"
    assert summary == {"external_table_action": "create"}


@pytest.mark.parametrize("source", ["guided", "command-line"])
def test_duckdb_thread_limit_reaches_the_adapter(tmp_path, source):
    arguments, options = [], {}
    if source == "guided":
        options = {"threads": 3}
    else:
        arguments = ["--platform", "duckdb", "--platform-option", "threads=3"]

    config, summary = _guided_run(tmp_path, "duckdb", *arguments, options=options)

    assert config["thread_limit"] == 3
    assert summary == {"threads": 3}


def test_options_for_another_platform_than_the_selected_one_stop_the_run(tmp_path):
    with pytest.raises(AssertionError, match=r"threads.*duckdb.*sqlite"):
        _guided_run(tmp_path, "sqlite", "--platform", "duckdb", "--platform-option", "threads=3")
