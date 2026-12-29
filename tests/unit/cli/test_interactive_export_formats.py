from datetime import datetime
from types import SimpleNamespace

import pytest
import yaml

from benchbox.cli import preferences, run_interactive
from benchbox.cli.config import ConfigManager
from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.results.exporter import ResultExportError
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _handle_result(config_path, tmp_path, monkeypatch):
    last_run = tmp_path / "last_run.yaml"
    monkeypatch.setattr(preferences, "get_last_run_path", lambda: last_run)
    state = SimpleNamespace(
        ctx=None,
        config=ConfigManager(config_path=config_path),
        benchmark_config=BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01),
        database_config=DatabaseConfig(type="duckdb", name="duckdb"),
        resolved_mode="sql",
        quiet=True,
        publish=False,
        tuning="notuning",
        phases_to_run=["power"],
        seed=None,
        resolved_run_plan=SimpleNamespace(iterations=1, non_replayable_options=(), requested_table_codec=None),
        output=None,
        table_mode="native",
    )
    result = BenchmarkResults(
        benchmark_name="TPC-H",
        platform="duckdb",
        scale_factor=0.01,
        execution_id="interactive-export",
        timestamp=datetime(2026, 1, 1, 12, 0, 0),
        duration_seconds=1.0,
        total_queries=1,
        successful_queries=1,
        failed_queries=0,
    )
    run_interactive._interactive_handle_result(state, result, BenchmarkOrchestrator(base_dir=str(tmp_path / "runs")))
    return last_run


def _exported_json(tmp_path):
    return list((tmp_path / "runs").rglob("*.json"))


def test_default_configuration_exports_json_and_saves_the_last_run(tmp_path, monkeypatch):
    last_run = _handle_result(tmp_path / "absent.yaml", tmp_path, monkeypatch)

    assert _exported_json(tmp_path)
    assert yaml.safe_load(last_run.read_text(encoding="utf-8"))["benchmark"] == "tpch"


@pytest.mark.parametrize("formats", [["json", "console"], ["console"]])
def test_saved_console_format_is_ignored_without_rewriting_the_file(tmp_path, monkeypatch, formats):
    config_path = tmp_path / "benchbox.yaml"
    config_path.write_text(yaml.safe_dump({"output": {"formats": formats}}), encoding="utf-8")
    before = config_path.read_bytes()

    last_run = _handle_result(config_path, tmp_path, monkeypatch)

    assert _exported_json(tmp_path)
    assert last_run.exists()
    assert config_path.read_bytes() == before


def test_unknown_saved_format_is_still_an_error(tmp_path, monkeypatch):
    config_path = tmp_path / "benchbox.yaml"
    config_path.write_text(yaml.safe_dump({"output": {"formats": ["json", "xml"]}}), encoding="utf-8")

    with pytest.raises(ResultExportError, match="Unknown export format: xml"):
        _handle_result(config_path, tmp_path, monkeypatch)
