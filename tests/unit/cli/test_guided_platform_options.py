from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import yaml
from click.testing import CliRunner
from rich.console import Console

import benchbox.cli.benchmarks as benchmarks_module
import benchbox.cli.dryrun as dryrun_module
import benchbox.cli.run_interactive as interactive_module
from benchbox.cli.commands.run import run
from benchbox.cli.commands.submit import _stage_submission_bundle
from benchbox.cli.database import DatabaseManager
from benchbox.cli.platform_hooks import PlatformHookRegistry
from benchbox.cli.tuning_runtime import build_baseline_unified_config
from benchbox.core.platform_config import dataframe_adapter_options, get_platform_config
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.anonymization import AnonymizationManager
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.platform_options import REDACTED_VALUE, build_platform_options_capture
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.platforms import get_platform_adapter
from benchbox.utils.clock import mono_time
from tests.fixtures.result_dict_fixtures import make_benchmark_results
from tests.unit.cli.test_platform_options_reach_adapters import (
    CROSS_CUTTING_OPTIONS,
    OPTION_CASES,
    AdapterReached,
    _dry_run_adapter_class,
)
from tests.unit.cli.test_redshift_external_options import _Config, _Profiler, credentials

run_module = sys.modules["benchbox.cli.commands.run"]

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _guided_run(
    tmp_path, platform, *arguments, table_mode="native", options=None, typed=None, shown=None, last_run=None, saves=None
):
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
    }
    if typed is None:
        answers["prompt_platform_options"] = options or {}

    def confirm(prompt, default=False):
        if "Reuse this configuration" in str(prompt):
            return last_run is not None
        words = str(prompt).split()
        if words[0] == "Enable" and words[1].rstrip("?") in (typed or {}):
            return typed[words[1].rstrip("?")]
        asked_to_configure = typed is not None and "Configure platform options" in str(prompt)
        return "Proceed" in str(prompt) or asked_to_configure or default

    def ask(prompt, default="", **_kwargs):
        if shown is not None:
            shown.append(f"{prompt} {default}")
        words = str(prompt).split()
        return (typed or {}).get(words[1], default) if words[0] == "Enter" else default

    adapter = Mock(side_effect=RuntimeError("recorded"))
    with ExitStack() as stack:
        for module in (run_module, interactive_module):
            stack.enter_context(patch.object(module, "sys", terminals))
        for name, answer in answers.items():
            stack.enter_context(patch.object(benchmarks_module, name, return_value=answer))
        stack.enter_context(patch.object(databases, "prompt_execution_style", return_value=None))
        stack.enter_context(patch.object(databases, "_display_platform_table"))
        stack.enter_context(patch("rich.prompt.Prompt.ask", side_effect=ask))
        stack.enter_context(patch.object(run_module, "DatabaseManager", return_value=databases))
        stack.enter_context(patch.object(run_module, "BenchmarkManager", return_value=benchmarks))
        stack.enter_context(patch.object(run_module, "SystemProfiler", return_value=_Profiler()))
        stack.enter_context(patch.object(interactive_module, "display_system_recommendations"))
        stack.enter_context(patch.object(interactive_module, "check_and_setup_platform_credentials", return_value=True))
        stack.enter_context(
            patch.object(interactive_module, "prompt_cloud_output_location", return_value="s3://bucket/data")
        )
        stack.enter_context(patch("benchbox.cli.onboarding.check_and_run_first_time_setup", return_value=False))
        stack.enter_context(patch("benchbox.cli.preferences.load_last_run_config", return_value=last_run))
        stack.enter_context(
            patch("benchbox.cli.tuning.run_tuning_wizard", return_value=build_baseline_unified_config())
        )
        stack.enter_context(patch("benchbox.cli.orchestrator.get_platform_adapter", adapter))
        stack.enter_context(patch("benchbox.cli.orchestrator.get_adapter", adapter))
        preview = stack.enter_context(
            patch.object(dryrun_module, "display_interactive_preview", wraps=dryrun_module.display_interactive_preview)
        )
        stack.enter_context(patch.object(run_module.Confirm, "ask", side_effect=confirm))
        stack.enter_context(patch("rich.prompt.IntPrompt.ask", side_effect=lambda _prompt, default: default))
        if saves is not None:
            stack.enter_context(patch("benchbox.cli.preferences.get_last_run_path", return_value=saves))
            stack.enter_context(
                patch.object(
                    run_module,
                    "_execute_orchestrated_run",
                    return_value=SimpleNamespace(validation_status="PASSED", execution_id="x", query_results=[]),
                )
            )
            stack.enter_context(patch.object(run_module, "_export_orchestrated_result", return_value={}))
            stack.enter_context(patch.object(run_module, "_render_post_run_charts"))
        result = CliRunner().invoke(
            run,
            ["--acknowledge-billable-platform", "--output", str(tmp_path / "out"), *arguments],
            obj={"config": _Config()},
        )
    if saves is not None:
        assert result.exit_code == 0, result.output
        return result.output
    assert adapter.called, result.output
    if shown is not None:
        shown.append(result.output)
    recorded = preview.call_args.kwargs["benchmark_config"].options.get("platform_options", {})
    return adapter.call_args.kwargs, preview.call_args.kwargs["platform_options"], recorded


@pytest.mark.parametrize("source", ["guided", "command-line"])
def test_redshift_table_action_reaches_the_adapter(credentials, tmp_path, source):
    credentials["external_table_action"] = "attach"
    arguments, options = ["--table-mode", "external"], {}
    if source == "guided":
        options = {"external_table_action": "create"}
    else:
        arguments += ["--platform", "redshift", "--platform-option", "external_table_action=create"]

    config, summary, _ = _guided_run(tmp_path, "redshift", *arguments, options=options)

    assert config["external_table_action"] == "create"
    assert summary == {"external_table_action": "create"}


@pytest.mark.parametrize(
    ("saved", "typed", "runs", "summarised", "answered"),
    [
        ("create", {}, "create", "create", None),
        ("create", {"external_table_action": "attach"}, "attach", "attach", "attach"),
        (None, {}, "attach", None, None),
    ],
    ids=["accepts-saved", "picks-registered-default-over-saved", "accepts-default"],
)
def test_prompt_shows_the_value_that_will_run(credentials, tmp_path, saved, typed, runs, summarised, answered):
    if saved:
        credentials["external_table_action"] = saved
    shown = []

    config, summary, recorded = _guided_run(tmp_path, "redshift", "--table-mode", "external", typed=typed, shown=shown)

    assert f"Enter external_table_action {runs if not typed else saved}" in shown
    assert config["external_table_action"] == runs
    assert (summary or {}).get("external_table_action") == summarised
    assert recorded.get("external_table_action") == answered


def test_command_line_beats_the_saved_setting_and_is_not_asked_again(credentials, tmp_path):
    credentials["external_table_action"] = "create"

    config, summary, _ = _guided_run(
        tmp_path,
        "redshift",
        "--table-mode",
        "external",
        "--platform",
        "redshift",
        "--platform-option",
        "external_table_action=attach",
        typed={"external_table_action": "create"},
    )

    assert config["external_table_action"] == "attach"
    assert summary == {"external_table_action": "attach"}


def test_accepting_a_saved_external_setting_does_not_stop_a_native_run(credentials, tmp_path):
    credentials["external_table_action"] = "create"

    _, summary, recorded = _guided_run(tmp_path, "redshift", typed={})

    assert (summary, recorded) == (None, {})


SECRET_OPTIONS = [
    ("clickhouse-cloud", "oauth_token"),
    ("databend", "dsn"),
    ("ducklake", "azure_connection_string"),
    ("ducklake", "s3_secret"),
    ("firebolt", "client_secret"),
    ("postgresql", "password"),
    ("quanton", "api_key"),
    ("questdb", "password"),
    ("synapse", "storage_sas_token"),
]
ASK_SECRETS = """
import json, pathlib, sys
from benchbox.cli.benchmarks import _prompt_single_option
from benchbox.cli.platform_hooks import PlatformHookRegistry
answers = [
    _prompt_single_option(name, PlatformHookRegistry.list_option_specs(platform)[name])
    for platform, name in json.loads(sys.argv[1])
]
pathlib.Path(sys.argv[2]).write_text(json.dumps(answers), encoding="utf-8")
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
def test_typed_secret_never_appears_on_a_real_terminal(tmp_path):
    import pty
    import termios

    answers = tmp_path / "answers.json"
    typed = [f"typed-secret-{index}-4b1d" for index in range(len(SECRET_OPTIONS))]
    screen = bytearray()
    keyboard, terminal = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", ASK_SECRETS, json.dumps(SECRET_OPTIONS), str(answers)],
        stdin=terminal,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,
    )

    def read_screen_until(condition, expectation):
        deadline = mono_time() + 45
        while not condition():
            assert mono_time() < deadline, f"{expectation}; screen: {screen.decode(errors='replace')[-400:]}"
            if select.select([keyboard], [], [], 0.02)[0]:
                screen.extend(os.read(keyboard, 4096))

    def typing_is_hidden():
        return not termios.tcgetattr(terminal)[3] & termios.ECHO

    answered = 0
    try:
        for (platform, name), secret in zip(SECRET_OPTIONS, typed, strict=True):
            prompt = f"Enter {name}".encode()
            read_screen_until(lambda: screen.find(prompt, answered) >= 0, f"{platform} {name} was not asked for")
            read_screen_until(typing_is_hidden, f"{platform} {name} was asked for with visible typing")
            answered = len(screen)
            os.write(keyboard, f"{secret}\n".encode())
        read_screen_until(lambda: process.poll() is not None, "the questions did not end")
        while select.select([keyboard], [], [], 0)[0]:
            screen.extend(os.read(keyboard, 4096))
    finally:
        process.kill()
        process.wait()
        os.close(terminal)
        os.close(keyboard)

    assert json.loads(answers.read_text(encoding="utf-8")) == typed
    assert all(name.encode() in screen for _, name in SECRET_OPTIONS)
    assert b"typed-secret" not in screen


@pytest.mark.parametrize("source", ["typed", "command line"])
def test_entered_secret_reaches_the_adapter_without_being_printed(credentials, tmp_path, source):
    shown = []
    arguments = (
        ("--platform", "singlestore", "--platform-option", "password=entered-secret-6e0a")
        if source == "command line"
        else ()
    )
    typed = {"password": "entered-secret-6e0a"} if source == "typed" else {}

    config, summary, _ = _guided_run(tmp_path, "singlestore", *arguments, typed=typed, shown=shown)

    assert config["password"] == "entered-secret-6e0a"
    assert "entered-secret-6e0a" not in "\n".join([*shown, str(summary)])


def test_typed_secret_is_in_no_export_or_submission(credentials, tmp_path):
    config, _, recorded = _guided_run(tmp_path, "singlestore", typed={"password": "entered-secret-6e0a"})
    captured, sources = build_platform_options_capture(requested_options=recorded, database_options=config)
    result = make_benchmark_results(
        execution_metadata={"run_config": {"platform_options": captured, "platform_option_sources": sources}}
    )
    exported = ResultExporter(output_dir=tmp_path / "exported").export_result(result, ["json", "csv", "html"])
    staging = tmp_path / "submission"
    staging.mkdir()
    submitted, _ = _stage_submission_bundle(exported["json"], [], AnonymizationManager(), staging)

    assert recorded["password"] == "entered-secret-6e0a"
    assert json.loads(submitted.read_text(encoding="utf-8"))["config"]["platform_options"]["password"] == REDACTED_VALUE
    assert set(exported) == {"json", "csv", "html"}
    for path in [submitted, *(tmp_path / "exported").rglob("*")]:
        assert path.is_dir() or b"entered-secret-6e0a" not in path.read_bytes(), path


def test_saved_secret_is_kept_without_being_printed(credentials, tmp_path):
    credentials["password"] = "saved-secret-9f2c"
    shown = []

    config, summary, recorded = _guided_run(tmp_path, "singlestore", typed={}, shown=shown)

    assert config["password"] == "saved-secret-9f2c"
    assert "saved-secret-9f2c" not in "\n".join([*shown, str(summary), str(recorded)])
    assert any(entry.startswith("Enter password") for entry in shown)


SAVED_CHOICES = [
    ("databricks", "databricks_clustering_strategy", "liquid_clustering", "z_order", None),
    ("gizmosql", "fetch_mode", "arrow", "rows", "arrow"),
]


@pytest.mark.parametrize(
    ("platform", "name", "saved", "other", "untouched"), SAVED_CHOICES, ids=[c[0] for c in SAVED_CHOICES]
)
@pytest.mark.parametrize("typed", [False, True], ids=["enter", "typed"])
def test_saved_choice_is_replaced_only_by_a_typed_answer(
    credentials, tmp_path, platform, name, saved, other, untouched, typed
):
    credentials[name] = saved

    config, summary, recorded = _guided_run(tmp_path, platform, typed={name: other} if typed else {})

    answered = other if typed else None
    assert config.get(name) == (answered or untouched)
    assert (summary or {}).get(name) == (answered or untouched)
    assert recorded.get(name) == answered


@pytest.mark.parametrize("source", ["guided", "command-line"])
def test_duckdb_thread_limit_reaches_the_adapter(tmp_path, source):
    arguments, options = [], {}
    if source == "guided":
        options = {"threads": 3}
    else:
        arguments = ["--platform", "duckdb", "--platform-option", "threads=3"]

    config, summary, _ = _guided_run(tmp_path, "duckdb", *arguments, options=options)

    assert config["thread_limit"] == 3
    assert summary == {"threads": 3}


def test_options_for_another_platform_than_the_selected_one_stop_the_run(tmp_path):
    with pytest.raises(AssertionError, match=r"threads.*duckdb.*sqlite"):
        _guided_run(tmp_path, "sqlite", "--platform", "duckdb", "--platform-option", "threads=3")


@pytest.mark.parametrize(
    ("platform", "name", "saved", "typed", "summarised"),
    [
        ("duckdb", "allow_third_party_extensions", None, {"allow_third_party_extensions": True}, "true"),
        ("redshift", "s3_bucket", ["first", "second"], {}, "first,second"),
    ],
    ids=["boolean", "list"],
)
def test_summary_shows_values_that_are_not_text(credentials, tmp_path, platform, name, saved, typed, summarised):
    if saved:
        credentials[name] = saved

    config, summary, _ = _guided_run(tmp_path, platform, typed=typed)

    assert config[name] == (saved or typed[name])
    assert summary[name] == (saved or typed[name])
    assert any(f"Platform ({name}):" in line and summarised in line for line in _rendered_preview(summary))


def _rendered_preview(platform_options):
    console = Console(width=200, record=True)
    dryrun_module.display_interactive_preview(
        DatabaseConfig(type="duckdb", name="DuckDB"),
        BenchmarkConfig(name="tpch", display_name="TPC-H"),
        ["load"],
        console_obj=console,
        platform_options=platform_options,
    )
    return console.export_text().splitlines()


OPTION_NAMES = sorted({name for specs in PlatformHookRegistry._option_specs.values() for name in specs})


@pytest.mark.parametrize("name", [name for name in OPTION_NAMES if name not in DatabaseConfig.model_fields])
def test_every_option_name_reads_back_its_value_not_a_config_attribute(name):
    platform = next(platform for platform, specs in PlatformHookRegistry._option_specs.items() if name in specs)
    held = DatabaseConfig(type=platform, name=platform, options={name: "stored"}, **{name: "stored"})
    absent = DatabaseConfig(type=platform, name=platform, options={name: "stored"})

    assert interactive_module._adapter_platform_values(SimpleNamespace(database_config=held)) == {name: "stored"}
    assert interactive_module._adapter_platform_values(SimpleNamespace(database_config=absent)) == {}


REFUSED_FOR_DECIMALS = {"cudf", "sqlite"}


@pytest.mark.parametrize("platform", sorted(PlatformHookRegistry._option_specs))
def test_guided_run_with_every_default_answer_reaches_the_adapter(credentials, tmp_path, platform):
    refusal = (
        pytest.raises(AssertionError, match="Use DuckDB instead") if platform in REFUSED_FOR_DECIMALS else nullcontext()
    )
    with refusal:
        _guided_run(tmp_path, platform, typed={})


def test_quick_restart_says_that_guided_platform_answers_are_not_replayed(tmp_path):
    saved_path = tmp_path / "last_run.yaml"
    _guided_run(tmp_path, "duckdb", typed={"threads": "3"}, saves=saved_path)
    saved = yaml.safe_load(saved_path.read_text(encoding="utf-8"))

    output = _guided_run(tmp_path, "duckdb", last_run=saved, saves=saved_path)

    assert saved["non_replayable_options"] == ["platform_options"]
    assert "execution option is not persisted for automatic replay: platform_options" in output


def test_quick_restart_after_accepting_every_answer_reports_no_platform_options(tmp_path):
    saved_path = tmp_path / "last_run.yaml"
    _guided_run(tmp_path, "duckdb", typed={}, saves=saved_path)

    assert "platform_options" not in yaml.safe_load(saved_path.read_text(encoding="utf-8"))["non_replayable_options"]


PLAN_OPTIONS = ("plan_capture_timeout_seconds", "plan_max_depth")
FROM_CONFIG_DROPS_PLAN_OPTIONS = [
    "athena-spark",
    "bigquery",
    "cedardb",
    "citus",
    "clickhouse",
    "clickhouse-cloud",
    "clickhouse-local",
    "clickhouse-server",
    "databricks",
    "doris",
    "ducklake",
    "gizmosql",
    "hardcharger",
    "paradedb",
    "pg-duckdb",
    "pg-mooncake",
    "postgresql",
    "quanton",
    "questdb",
    "singlestore",
    "starrocks",
    "timescaledb",
]
GATEWAY_SETTINGS = (
    "gateway_ca_bundle",
    "gateway_host",
    "gateway_ocsp_fail_open",
    "gateway_port",
    "gateway_protocol",
    "allow_insecure_gateway",
)
NOT_ADAPTER_ARGUMENTS = {
    **{
        (platform, name): "the adapter's from_config does not forward plan options, in direct runs too"
        for platform in FROM_CONFIG_DROPS_PLAN_OPTIONS
        for name in PLAN_OPTIONS
    },
    **{("databricks", name): "used only when a gateway is selected" for name in GATEWAY_SETTINGS},
    **{
        ("databricks", name): "applied through the run's data organization; a saved value is not applied"
        for name in ("databricks_clustering_strategy", "liquid_clustering_columns")
    },
    ("datafusion", "allow_third_party_extensions"): "DataFrame mode only",
    ("lakesail", "allow_third_party_extensions"): "DataFrame mode only",
}
OPTIONS_BY_PLATFORM = [
    pytest.param(platform, name, id=f"{platform}-{name}")
    for platform, specs in sorted(PlatformHookRegistry._option_specs.items())
    for name in sorted(specs)
    if name not in CROSS_CUTTING_OPTIONS
]


def _non_default_answer(platform, name):
    spec = PlatformHookRegistry.list_option_specs(platform)[name]
    case = OPTION_CASES.get(platform, {}).get(name)
    if case:
        raw, kwarg, expected = case
        return spec.parse(raw), kwarg, expected
    if spec.choices:
        value = next(choice for choice in spec.choices if choice != spec.default)
    elif isinstance(spec.default, bool):
        value = not spec.default
    else:
        value = _first_parsed(spec, ("7", "true", "sweep-value"))
    return value, name, value


def _first_parsed(spec, candidates):
    for raw in candidates:
        try:
            return spec.parse(raw)
        except ValueError:
            continue
    raise ValueError(f"no sample value for {spec.name}")


@pytest.mark.parametrize(("platform", "name"), OPTIONS_BY_PLATFORM)
def test_every_guided_answer_is_an_adapter_argument(monkeypatch, credentials, platform, name):
    answer, kwarg, expected = _non_default_answer(platform, name)
    adapter_class = _dry_run_adapter_class(platform)
    dataframe = PlatformRegistry.get_default_mode(platform) == "dataframe"
    databases = DatabaseManager()
    state = SimpleNamespace(
        database_config=DatabaseConfig(
            type=platform, name=platform, execution_mode="dataframe" if dataframe else "sql"
        ),
        platform_key=None,
        parsed_platform_options={},
        explicit_platform_option_keys=frozenset(),
        verbosity_payload={},
        _interactive_platform_options={name: answer},
        logger=None,
    )
    interactive_module._interactive_apply_platform_options(state, databases)

    if dataframe:
        seen = dataframe_adapter_options(state.database_config)
    else:
        seen = _constructor_arguments(monkeypatch, adapter_class, platform, state.database_config)

    passed = kwarg in seen and (expected(seen[kwarg]) if callable(expected) else str(seen[kwarg]) == str(expected))
    assert passed is ((platform, name) not in NOT_ADAPTER_ARGUMENTS), NOT_ADAPTER_ARGUMENTS.get((platform, name))


def _constructor_arguments(monkeypatch, adapter_class, platform, database_config):
    seen = {}

    def spy(_self, **kwargs):
        seen.update(kwargs)
        raise AdapterReached

    monkeypatch.setenv("NO_GCE_CHECK", "true")
    monkeypatch.setattr(adapter_class, "__init__", spy)
    with pytest.raises(AdapterReached):
        get_platform_adapter(platform, **get_platform_config(database_config, None, "tpch", 0.01))
    return seen
