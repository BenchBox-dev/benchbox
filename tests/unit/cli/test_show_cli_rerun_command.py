from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import benchbox.utils.printing as printing
from benchbox.cli.commands.results import results
from benchbox.cli.commands.run import run
from benchbox.cli.config import ConfigManager
from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.results.schema import build_result_payload
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class ExecutionReached(Exception):
    pass


def _context_of_run(monkeypatch, *options):
    seen = []

    def spy(self, *args, **kwargs):
        seen.append(kwargs["execution_context"])
        raise ExecutionReached

    monkeypatch.setattr(BenchmarkOrchestrator, "execute_benchmark", spy)
    arguments = ["--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive", *options]
    outcome = CliRunner().invoke(run, arguments, obj={"config": ConfigManager()})
    assert seen, outcome.output
    return seen[0]


def _show_cli(monkeypatch, tmp_path: Path, payload) -> str:
    monkeypatch.setattr(printing, "_STD_CONSOLE", None)
    monkeypatch.setattr(printing, "_QUIET", False)
    result_file = tmp_path / "result.json"
    result_file.write_text(json.dumps(payload, default=str), encoding="utf-8")
    outcome = CliRunner().invoke(results, ["show-cli", str(result_file)])
    assert outcome.exit_code == 0, outcome.output
    return " ".join(outcome.output.split())


@pytest.mark.parametrize(
    ("options", "printed", "saved"),
    [
        (
            ("--capture-plans", "--analyze-plans", "--plan-config", "queries:1"),
            ("--analyze-plans", "--plan-config queries:1"),
            {"analyze_plans": True, "plan_queries": ["1"]},
        ),
        (
            ("--analyze-plans", "--plan-config", "queries:1"),
            ("--analyze-plans", "--plan-config queries:1"),
            {"analyze_plans": True, "plan_queries": ["1"]},
        ),
        (
            ("--capture-plans", "--no-analyze-plans", "--plan-config", "queries:1,6,strict:true"),
            ("--no-analyze-plans", "--plan-config queries:1,6,strict:true"),
            {"analyze_plans": False, "plan_queries": ["1", "6"]},
        ),
        ((), (), {}),
    ],
)
def test_rerun_command_repeats_the_plan_options_of_a_saved_run(monkeypatch, tmp_path, options, printed, saved):
    context = _context_of_run(monkeypatch, *options)
    result = make_benchmark_results()
    result.execution_context = context.model_dump(mode="json")
    payload = build_result_payload(result)

    assert {
        key: payload["execution"][key] for key in ("analyze_plans", "plan_queries") if key in payload["execution"]
    } == saved
    output = _show_cli(monkeypatch, tmp_path, payload)
    for fragment in printed:
        assert fragment in " ".join(context.to_cli_args())
        assert fragment in output
    if not printed:
        assert "analyze-plans" not in output
        assert "--plan-config" not in output


@pytest.mark.parametrize("key", ["execution", "execution_context"])
def test_result_saved_without_the_new_fields_prints_the_same_command(monkeypatch, tmp_path, key):
    saved = {"entry_point": "cli", "mode": "sql", "capture_plans": True, "strict_plan_capture": True}
    payload = {"platform": "duckdb", "benchmark_name": "tpch", "scale_factor": 0.01, key: saved}

    output = _show_cli(monkeypatch, tmp_path, payload)

    assert (
        "benchbox run --platform duckdb --benchmark tpch --scale 0.01 --capture-plans --plan-config strict:true "
        in f"{output} "
    )
