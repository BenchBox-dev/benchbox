from __future__ import annotations

import logging
import types
from datetime import datetime
from typing import Any

from rich.markup import escape

from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.cli.shared import console
from benchbox.core.results.failed_run import write_failed_run_artifact
from benchbox.utils.printing import fatal

logger = logging.getLogger(__name__)


def report_failed_run_artifact(s: types.SimpleNamespace, result: Any, orchestrator: BenchmarkOrchestrator) -> None:
    if result.validation_status != "FAILED":
        return
    directories = orchestrator.directory_manager
    result_path = directories.get_result_path(
        s.benchmark,
        s.scale,
        s.platform.lower(),
        datetime.now().strftime("%Y%m%d_%H%M%S"),
        result.execution_id,
        mode=s.resolved_mode,
    )
    try:
        artifact_path = write_failed_run_artifact(result, directories.results_dir, result_path.stem)
    except Exception as exc:
        logger.warning("Could not write the failed-run artifact: %s", exc)
        fatal(f"Could not write the failed-run artifact: {exc}")
        return
    if s.quiet:
        fatal(f"Failed-run artifact: {artifact_path}")
    else:
        console.print(f"Failed-run artifact: [dim]{escape(str(artifact_path))}[/dim]")
