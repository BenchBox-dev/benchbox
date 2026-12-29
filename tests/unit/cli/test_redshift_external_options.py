from __future__ import annotations

import sys
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

import benchbox.cli.benchmarks as benchmarks_module
import benchbox.cli.run_interactive as interactive_module
from benchbox.cli.commands.run import run
from benchbox.cli.database import DatabaseManager
from benchbox.cli.tuning_runtime import build_baseline_unified_config
from benchbox.core.schemas import BenchmarkConfig, SystemProfile

run_module = sys.modules["benchbox.cli.commands.run"]

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CREDENTIALS = {"host": "wg.1.us-east-1.redshift-serverless.amazonaws.com", "username": "u", "password": "p"}
STORAGE_REQUIRED = "Cloud platform requires --output parameter"


class _Config:
    config_path = "<test-config>"

    def get(self, _key, default=None):
        return default

    def validate_config(self):
        return True


class _Profiler:
    def get_system_profile(self):
        return SystemProfile(
            os_name="Linux",
            os_version="6",
            architecture="x86_64",
            cpu_model="cpu",
            cpu_cores_physical=4,
            cpu_cores_logical=8,
            memory_total_gb=16,
            memory_available_gb=8,
            python_version="3.12",
            disk_space_gb=100,
            timestamp=datetime(2026, 1, 1),
        )

    def display_profile(self, profile):
        pass


@pytest.fixture
def credentials():
    saved = dict(CREDENTIALS)
    manager = "benchbox.security.credentials.CredentialManager"
    with (
        patch(f"{manager}.has_credentials", return_value=True),
        patch(f"{manager}.get_platform_credentials", return_value=saved),
        patch("benchbox.core.platform_registry.PlatformRegistry.is_platform_available", return_value=True),
        patch("benchbox.utils.runtime_env._get_installed_version", return_value="2.1.0"),
    ):
        yield saved


def _guided_run(tmp_path, *arguments, table_mode="native", options=None, location=None):
    terminal = SimpleNamespace(isatty=lambda: True)
    terminals = SimpleNamespace(stdin=terminal, stdout=terminal, exit=sys.exit)
    databases = DatabaseManager()
    benchmarks = Mock(benchmarks={"tpch": {"display_name": "TPC-H", "num_queries": 22}})
    benchmarks.select_benchmark.return_value = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01)
    answers = {
        "prompt_table_mode": table_mode,
        "prompt_phases": ["load", "power"],
        "prompt_query_subset": None,
        "prompt_official_mode": (False, None),
        "prompt_seed": 7,
        "prompt_force_regeneration": None,
        "prompt_validation_mode": None,
        "prompt_capture_plans": False,
        "prompt_output_location": None,
        "prompt_table_format": (None, None),
        "prompt_verbose_output": 0,
        "prompt_platform_options": options or {},
    }
    with ExitStack() as stack:
        for module in (run_module, interactive_module):
            stack.enter_context(patch.object(module, "sys", terminals))
        for name, answer in answers.items():
            stack.enter_context(patch.object(benchmarks_module, name, return_value=answer))
        stack.enter_context(patch.object(databases, "prompt_execution_style", return_value="sql-cloud"))
        stack.enter_context(
            patch.object(databases, "select_database", side_effect=lambda **_: databases.create_config("redshift"))
        )
        stack.enter_context(patch.object(run_module, "DatabaseManager", return_value=databases))
        stack.enter_context(patch.object(run_module, "BenchmarkManager", return_value=benchmarks))
        stack.enter_context(patch.object(run_module, "SystemProfiler", return_value=_Profiler()))
        stack.enter_context(patch.object(run_module, "BenchmarkOrchestrator"))
        stack.enter_context(patch.object(run_module, "_export_orchestrated_result", return_value={}))
        stack.enter_context(patch.object(run_module, "_render_post_run_charts"))
        stack.enter_context(patch.object(interactive_module, "display_system_recommendations"))
        stack.enter_context(patch.object(interactive_module, "check_and_setup_platform_credentials", return_value=True))
        stack.enter_context(patch("benchbox.cli.onboarding.check_and_run_first_time_setup", return_value=False))
        stack.enter_context(patch("benchbox.cli.preferences.load_last_run_config", return_value=None))
        stack.enter_context(patch("benchbox.cli.preferences.save_last_run_config"))
        stack.enter_context(
            patch("benchbox.cli.tuning.run_tuning_wizard", return_value=build_baseline_unified_config())
        )
        stack.enter_context(patch("benchbox.cli.dryrun.display_interactive_preview"))
        stack.enter_context(
            patch.object(
                run_module.Confirm, "ask", side_effect=lambda prompt, default=False: "Proceed" in str(prompt) or default
            )
        )
        ask_location = stack.enter_context(
            patch.object(interactive_module, "prompt_cloud_output_location", return_value=location)
        )
        execute = stack.enter_context(
            patch.object(
                run_module,
                "_execute_orchestrated_run",
                return_value=SimpleNamespace(validation_status="PASSED", execution_id="x", query_results=[]),
            )
        )
        result = CliRunner().invoke(run, ["--acknowledge-billable-platform", *arguments], obj={"config": _Config()})
    return SimpleNamespace(result=result, asked=ask_location.called, started=execute.called)


@pytest.mark.parametrize(
    ("arguments", "table_mode"),
    [((), "external"), (("--table-mode", "external"), "native")],
    ids=["chosen-in-the-guide", "given-on-the-command-line"],
)
def test_guided_attach_run_is_not_asked_for_a_cloud_location(credentials, tmp_path, arguments, table_mode):
    guided = _guided_run(tmp_path, *arguments, table_mode=table_mode)
    assert guided.result.exit_code == 0, guided.result.output
    assert (guided.asked, guided.started) == (False, True)


@pytest.mark.parametrize("source", ["saved", "guided", "command-line"])
def test_guided_create_run_is_asked_and_cannot_start_without_storage(credentials, tmp_path, source):
    arguments, options = ["--table-mode", "external"], {}
    if source == "saved":
        credentials["external_table_action"] = "create"
    elif source == "guided":
        options = {"external_table_action": "create"}
    else:
        arguments += ["--platform", "redshift", "--platform-option", "external_table_action=create"]

    refused = _guided_run(tmp_path, *arguments, options=options)
    assert refused.asked and not refused.started
    assert refused.result.exit_code == 1 and STORAGE_REQUIRED in refused.result.output

    allowed = _guided_run(tmp_path, *arguments, options=options, location="s3://bucket/data")
    assert allowed.result.exit_code == 0, allowed.result.output
    assert allowed.asked and allowed.started


def test_guided_native_run_is_still_asked(credentials, tmp_path):
    guided = _guided_run(tmp_path, location="s3://bucket/data")
    assert guided.result.exit_code == 0, guided.result.output
    assert guided.asked and guided.started


@pytest.mark.parametrize(
    "option", [("external_schema", "lake"), ("external_table_action", "create")], ids=lambda option: option[0]
)
def test_guided_native_run_refuses_an_external_answer(credentials, tmp_path, option):
    guided = _guided_run(tmp_path, options=dict([option]), location="s3://bucket/data")
    assert guided.result.exit_code == 1
    assert option[0] in guided.result.output and "--table-mode external" in guided.result.output
    assert not guided.asked and not guided.started


def test_guided_native_run_may_accept_the_default_answers(credentials, tmp_path):
    guided = _guided_run(tmp_path, options={"external_table_action": "attach"}, location="s3://bucket/data")
    assert guided.result.exit_code == 0, guided.result.output
    assert guided.started


def _direct_run(*arguments):
    with (
        patch.object(run_module, "_execute_orchestrated_run", side_effect=RuntimeError("reached execution")) as execute,
        patch.object(run_module, "BenchmarkOrchestrator"),
        patch.object(run_module, "SystemProfiler", return_value=_Profiler()),
    ):
        result = CliRunner().invoke(
            run,
            ["--platform", "redshift", "--benchmark", "tpch", "--scale", "0.01", "--phases", "power"]
            + ["--non-interactive", "--acknowledge-billable-platform", *arguments],
            obj={"config": _Config()},
        )
    return result, execute.called


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("value", ["external_schema=lake", "external_table_action=attach"])
def test_external_option_in_native_mode_is_an_error_that_names_it(credentials, tmp_path, value, dry_run):
    extra = ["--dry-run", str(tmp_path / "plan")] if dry_run else []
    result, started = _direct_run("--platform-option", value, *extra)
    assert result.exit_code == 1 and not started
    assert value.split("=")[0] in result.output and "--table-mode external" in result.output
    assert not (tmp_path / "plan").exists()


def test_both_external_options_are_named_together(credentials):
    result, _ = _direct_run(
        "--platform-option", "external_table_action=create", "--platform-option", "external_schema=lake"
    )
    assert result.exit_code == 1 and "external_schema, external_table_action" in result.output


def test_saved_external_settings_do_not_stop_a_native_run(credentials):
    credentials.update(external_schema="lake", external_table_action="attach")
    _, started = _direct_run()
    assert started


def test_external_options_are_accepted_in_external_mode(credentials):
    _, started = _direct_run("--table-mode", "external", "--platform-option", "external_schema=lake")
    assert started
