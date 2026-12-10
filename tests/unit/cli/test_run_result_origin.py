from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.cli.commands import run as run_module

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _export(result_source: str | None) -> SimpleNamespace:
    result = SimpleNamespace(execution_id="e1", output_filename=None)
    orchestrator = MagicMock()
    orchestrator.directory_manager.get_result_path.return_value.name = "result.json"
    with (
        patch.object(run_module, "ResultExporter", return_value=MagicMock()),
        patch.object(run_module, "_print_tuning_verification_summary"),
        patch.object(run_module, "_print_template_evidence_warning"),
    ):
        run_module._export_orchestrated_result(
            orchestrator=orchestrator,
            result=result,
            benchmark="tpch",
            scale=0.01,
            platform_label="duckdb",
            mode_label="sql",
            quiet=True,
            result_source=result_source,
        )
    return result


def test_a_run_without_a_result_source_records_maintainer() -> None:
    assert _export(None).result_source == "maintainer"


def test_an_explicit_result_source_is_recorded_unchanged() -> None:
    assert _export("ci").result_source == "ci"


def test_the_result_source_choices_include_the_two_recorded_origins() -> None:
    option = next(param for param in run_module.run.params if param.name == "result_source")
    assert {"ci", "maintainer"} <= set(option.type.choices)
