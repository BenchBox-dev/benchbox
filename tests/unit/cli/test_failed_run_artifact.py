from __future__ import annotations

import fnmatch
import importlib
import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from benchbox.cli.commands import run as run_module
from benchbox.cli.commands.aggregate import aggregate
from benchbox.cli.commands.submit import submit
from benchbox.cli.config import DirectoryManager
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.failed_run import FAILED_RUN_DIRNAME
from benchbox.core.results.loader import find_latest_result, load_result_file
from benchbox.core.schemas import ExecutionContext
from benchbox.core.visualization.result_plotter import ResultPlotter
from benchbox.validation.bundle import FAILED_RUN_SUFFIX, validate_bundles
from tests.fixtures.qualification_receipts import RUN_TIMESTAMP, make_receipt
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _private_results_root(monkeypatch):
    monkeypatch.delenv("BENCHBOX_RESULTS_DIR", raising=False)
    monkeypatch.delenv("BENCHBOX_OUTPUT_DIR", raising=False)


def _failed_qualification_result(**extras):
    return make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="TPC-H",
        execution_id="run-1",
        platform="PlatformA",
        scale_factor=1.0,
        timestamp=RUN_TIMESTAMP,
        validation_status="FAILED",
        validation_details={"qualification": make_receipt(verdicts={"3": "mismatch"})},
        **extras,
    )


def _settings(tmp_path: Path, *, quiet: bool = False) -> SimpleNamespace:
    ctx = MagicMock()
    ctx.exit.side_effect = SystemExit
    return SimpleNamespace(
        ctx=ctx,
        quiet=quiet,
        publish=False,
        benchmark="tpch",
        scale=1.0,
        platform="PlatformA",
        resolved_mode="sql",
    )


def _run_failed(tmp_path: Path, result, *, quiet: bool = False) -> Path:
    orchestrator = SimpleNamespace(directory_manager=DirectoryManager(str(tmp_path)))
    settings = _settings(tmp_path, quiet=quiet)
    with pytest.raises(SystemExit):
        run_module._direct_handle_result(settings, result, orchestrator, MagicMock())
    settings.ctx.exit.assert_called_once_with(1)
    results_dir = orchestrator.directory_manager.results_dir
    artifacts = sorted((results_dir / FAILED_RUN_DIRNAME).glob(f"*{FAILED_RUN_SUFFIX}"))
    assert len(artifacts) == 1
    assert sorted(path.name for path in results_dir.glob("*.json")) == []
    return artifacts[0]


def test_failed_qualification_writes_the_receipt_and_timings(tmp_path, capsys):
    result = _failed_qualification_result(
        query_results=[{"query_id": "1", "execution_time_ms": 12.0, "status": "SUCCESS"}],
        total_queries=1,
        successful_queries=1,
    )
    artifact = _run_failed(tmp_path, result)
    payload = json.loads(artifact.read_text(encoding="utf-8"))

    assert payload["validation_status"] == "FAILED"
    assert payload["failure_summary"].startswith("Benchmark failed: FAILED: qualification failed")
    receipt = payload["validation_details"]["qualification"]
    assert [s["statement"] for s in receipt["statements"] if s["verdict"] == "mismatch"] == ["3"]
    assert payload["result"]["queries"][0]["id"] == "1"
    assert f"Failed-run artifact: {artifact}" in capsys.readouterr().out.replace("\n", "")


def test_failed_run_with_a_real_execution_context_serializes_its_timestamp(tmp_path):
    context = ExecutionContext(entry_point="cli").model_dump()
    result = _failed_qualification_result(execution_context=context)

    payload = json.loads(_run_failed(tmp_path, result).read_text(encoding="utf-8"))

    assert payload["result"]["execution"]["timestamp"] == context["invocation_timestamp"].isoformat()


def test_failed_stage_writes_the_artifact_and_names_it_on_stderr_when_quiet(tmp_path, capsys):
    stages = [{"stage": "post_load", "status": "FAILED", "errors": ["store_sales is empty"]}]
    result = make_benchmark_results(
        benchmark_id="tpcds",
        benchmark_name="TPC-DS",
        execution_id="run-2",
        platform="PlatformA",
        scale_factor=1.0,
        validation_status="FAILED",
        validation_details={"stages": stages},
    )
    artifact = _run_failed(tmp_path, result, quiet=True)
    payload = json.loads(artifact.read_text(encoding="utf-8"))

    assert payload["validation_details"]["stages"] == stages
    assert "store_sales is empty" in payload["failure_summary"]
    output = capsys.readouterr()
    assert output.out == ""
    assert str(artifact) in output.err.replace("\n", "")


def test_interrupted_run_writes_no_artifact(tmp_path):
    result = make_benchmark_results(execution_id="run-3", validation_status="INTERRUPTED")
    orchestrator = SimpleNamespace(directory_manager=DirectoryManager(str(tmp_path)))
    settings = _settings(tmp_path)
    with pytest.raises(SystemExit):
        run_module._direct_handle_result(settings, result, orchestrator, MagicMock())
    assert not (orchestrator.directory_manager.results_dir / FAILED_RUN_DIRNAME).exists()


def test_unwritable_artifact_still_exits_one_without_a_path(tmp_path, capsys):
    orchestrator = SimpleNamespace(directory_manager=DirectoryManager(str(tmp_path)))
    (orchestrator.directory_manager.results_dir / FAILED_RUN_DIRNAME).write_text("blocked", encoding="utf-8")
    settings = _settings(tmp_path)
    with pytest.raises(SystemExit):
        run_module._direct_handle_result(settings, _failed_qualification_result(), orchestrator, MagicMock())
    settings.ctx.exit.assert_called_once_with(1)
    output = capsys.readouterr()
    assert "Failed-run artifact" not in output.out
    assert "Could not write the failed-run artifact" in output.err


def test_passed_run_output_is_the_exported_path_and_writes_no_failed_artifact(tmp_path, capsys):
    result = make_benchmark_results(execution_id="run-4", validation_status="PASSED")
    orchestrator = SimpleNamespace(directory_manager=DirectoryManager(str(tmp_path)))
    settings = _settings(tmp_path, quiet=True)
    settings.resolved_run_plan = SimpleNamespace(iterations=1, non_replayable_options=(), requested_table_codec=None)
    for name, value in {
        "platform": "PlatformA",
        "tuning": "notuning",
        "phases_to_run": ["power"],
        "compress_data": False,
        "compression_type": "none",
        "compression_level": None,
        "test_execution_type": "power",
        "seed": None,
        "output": None,
        "table_mode": "native",
    }.items():
        setattr(settings, name, value)
    exported = {"json": tmp_path / "exported.json"}

    with (
        patch.object(run_module, "_export_orchestrated_result", return_value=exported),
        patch.object(run_module, "_render_post_run_charts"),
        patch("benchbox.cli.preferences.save_last_run_config"),
    ):
        run_module._direct_handle_result(settings, result, orchestrator, SimpleNamespace(concurrency=1, queries=None))

    assert capsys.readouterr().out == f"{exported['json']}\n"
    settings.ctx.exit.assert_not_called()
    assert not (orchestrator.directory_manager.results_dir / FAILED_RUN_DIRNAME).exists()


@pytest.fixture
def failed_artifact(tmp_path) -> Path:
    return _run_failed(tmp_path, _failed_qualification_result())


def _load_script(name: str, relative: str):
    path = REPO_ROOT / relative
    sys.path.insert(0, str(path.parent))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(path.parent))


def test_loader_refuses_the_artifact(failed_artifact):
    with pytest.raises(Exception, match="schema version"):
        load_result_file(failed_artifact)


def test_submit_refuses_the_artifact(failed_artifact):
    outcome = CliRunner().invoke(submit, [str(failed_artifact), "--dry-run"])
    assert outcome.exit_code != 0
    assert "Loaded:" not in outcome.output


def test_seed_staging_refuses_the_artifact(failed_artifact, tmp_path, monkeypatch):
    for name in ("SEED_STATUS_FILE", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    from scripts.stage_seed_corpus_bundle import stage_seed_bundle

    staged = tmp_path / "staged"

    assert stage_seed_bundle(failed_artifact, staged) is False
    assert not list(staged.glob("*.json"))


def test_corpus_validation_fails_on_a_committed_artifact(failed_artifact, tmp_path, capsys):
    validate_corpus = _load_script("validate_corpus", "results-data/validate_corpus.py")
    bundles_dir = tmp_path / "bundles"
    bundles_dir.mkdir()
    committed = bundles_dir / failed_artifact.name
    committed.write_text(failed_artifact.read_text(encoding="utf-8"), encoding="utf-8")

    assert validate_corpus.discover_bundles(bundles_dir) == [committed]
    assert validate_corpus.main(bundles_dir) != 0
    assert validate_bundles([committed])[0].errors


def test_every_directory_reader_skips_the_artifact_even_beside_a_result(failed_artifact, tmp_path):
    beside = failed_artifact.parent.parent / failed_artifact.name
    beside.write_text(failed_artifact.read_text(encoding="utf-8"), encoding="utf-8")
    results_dir = beside.parent
    assert find_latest_result(results_dir) is None
    assert ResultExporter(output_dir=str(results_dir)).list_results() == []
    assert ResultPlotter._expand_sources([results_dir]) == []
    output = tmp_path / "aggregate.csv"
    outcome = CliRunner().invoke(aggregate, [str(results_dir), "--output", str(output)])
    assert outcome.exit_code != 0
    assert not output.exists()


def test_seed_corpus_workflow_result_locator_excludes_the_artifact(failed_artifact):
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/seed-corpus.yml").read_text(encoding="utf-8"))
    steps = [step for job in workflow["jobs"].values() for step in job["steps"]]
    script = next(step["run"] for step in steps if step.get("name") == "Locate result bundle")
    tokens = shlex.split(next(line for line in script.replace("\\\n", " ").splitlines() if "find " in line))
    clauses = [(tokens[i - 1] == "!", tokens[i + 1]) for i, token in enumerate(tokens) if token == "-name"]
    selected = all(fnmatch.fnmatch(failed_artifact.name, glob) != negated for negated, glob in clauses)
    assert not selected


def test_publisher_refuses_the_artifact_as_a_bundle(failed_artifact, tmp_path):
    from benchbox.core.publishing.bundle_publisher import BundlePublisher

    outcome = BundlePublisher(tmp_path / "destination", store=MagicMock()).publish(failed_artifact)

    assert not outcome.success
    assert any("Expected a primary .json result bundle" in error for error in outcome.errors)
