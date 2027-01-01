from __future__ import annotations

import csv
import io
import json
import logging
import os
import stat
import uuid
from collections.abc import Iterable
from datetime import datetime
from html import escape as html_escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Union

from rich.console import Console

if TYPE_CHECKING:
    from cloudpathlib import CloudPath

    from benchbox.utils.cloud_storage import DatabricksPath

PathLike = Union[Path, "CloudPath", "DatabricksPath"]

from benchbox.core.execution_variant import EXACT_MONEY, MONEY_TYPE_KEY
from benchbox.core.results.anonymization import (
    AnonymizationConfig,
    AnonymizationManager,
    anonymize_applied_tuning_payload,
    ensure_public_pseudonym_salt,
    public_plans_payload,
)
from benchbox.core.results.canonical_json import canonical_json_text
from benchbox.core.results.comparison_modes import IncomparableModesError, bundle_mode_differences
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.normalizer import (
    NormalizedQuery,
    is_failed_query_status,
    normalize_result_dict,
    representative_query_runs,
    representative_query_times,
)
from benchbox.core.results.plans_companion import plans_companion_text
from benchbox.core.results.platform_options import REDACTED_VALUE, _is_username_key
from benchbox.core.results.query_workload_policy import vector_recall_comparison
from benchbox.core.results.result_outcome import outcome_for_result, outcome_words
from benchbox.core.results.scale_compatibility import check_scale_compatibility
from benchbox.core.results.schema import (
    SchemaV2ValidationError,
    SchemaV2Validator,
    build_applied_ledger_payload,
    build_plans_payload,
    build_result_payload,
    build_tuning_payload,
    inline_tuning_artifacts,
)
from benchbox.core.results.schema_policy import (
    is_loader_supported_result_schema,
    result_schema_version_value,
)
from benchbox.core.results.tpcdi_audit import LEGACY_TPCDI_REFUSAL, is_legacy_tpcdi_bundle
from benchbox.core.results.tuning_compatibility import check_tuning_compatibility
from benchbox.core.runtime_paths import resolve_results_dir
from benchbox.utils.cloud_storage import create_path_handler, is_cloud_path
from benchbox.validation.bundle import NON_RESULT_SUFFIXES, unanonymized_plans_findings

logger = logging.getLogger(__name__)

ResultLike = BenchmarkResults
QueryResultLike = "QueryResult | dict[str, Any]"


def _has_only_recorded_cost(result: BenchmarkResults) -> bool:
    return bool(result.cost_summary and result.cost_summary.get("normalized_cost")) and not any(
        (row.get("resource_usage") if isinstance(row, dict) else getattr(row, "resource_usage", None))
        for row in result.query_results or []
    )


class ResultExportError(RuntimeError):
    pass


def _redact_usernames(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): REDACTED_VALUE if _is_username_key(str(key)) else _redact_usernames(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_redact_usernames(item) for item in value]
    return value


def compatibility_warnings(comparison: dict[str, Any]) -> list[tuple[str, str, str]]:
    checks = (
        ("Data generation", "generation_compatibility"),
        ("Tuning", "tuning_compatibility"),
        ("Scale factor", "scale_compatibility"),
    )
    recorded = ((label, comparison.get(key) or {}) for label, key in checks)
    return [
        (label, str(check.get("status") or "unknown"), str(check["warning"]))
        for label, check in recorded
        if check.get("warning")
    ]


def vector_recall_line(comparison: dict[str, Any]) -> str | None:
    recall = comparison.get("vector_recall")
    if not recall:
        return None
    sides = [f"{side} {recall.get(side) or 'not recorded'}" for side in ("baseline", "current")]
    return "Q5 recall@10: " + "; ".join([*sides, *filter(None, [recall.get("note")])])


def _comparison_notices_html(comparison: dict[str, Any]) -> str:
    warnings_html = "".join(
        '<div class="metric regressed" style="margin-bottom: 20px;">'
        f"<h3>{label} warning</h3>"
        f"<p>{html_escape(warning, quote=True)}</p></div>"
        for label, _, warning in compatibility_warnings(comparison)
    )
    recall = vector_recall_line(comparison)
    return warnings_html + (f"<p>{html_escape(recall, quote=True)}</p>" if recall else "")


class ResultExporter:
    EXPORTER_NAME = "benchbox-exporter"

    def __init__(
        self,
        output_dir: str | Path | None = None,
        anonymize: bool = False,
        anonymization_config: AnonymizationConfig | None = None,
        console: Console | None = None,
        plan_history_dir: str | Path | None = None,
    ):
        if output_dir is None:
            self.output_dir = resolve_results_dir(env=os.environ)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self.is_cloud_output = False
        else:
            if is_cloud_path(str(output_dir)):
                self.output_dir = create_path_handler(output_dir)
                self.is_cloud_output = True
            else:
                self.output_dir = Path(output_dir)
                try:
                    self.output_dir.mkdir(parents=True, exist_ok=True)
                except (FileNotFoundError, PermissionError, OSError) as exc:
                    raise FileNotFoundError(str(exc)) from exc
                self.is_cloud_output = False

        self.console = console or Console()
        self.anonymize = anonymize
        if anonymize:
            config = anonymization_config or AnonymizationConfig(machine_id_salt=ensure_public_pseudonym_salt()[0])
            self.anonymization_manager = AnonymizationManager(config)
        else:
            self.anonymization_manager = None
        self._validator = SchemaV2Validator()

        resolved_plan_history_dir = plan_history_dir or os.environ.get("BENCHBOX_PLAN_HISTORY_DIR")
        self.plan_history_dir = Path(resolved_plan_history_dir) if resolved_plan_history_dir else None

    def _write_file(self, file_path: Path, content: str, mode: str = "w") -> None:
        if self.is_cloud_output and hasattr(file_path, "write_bytes"):
            file_path.write_bytes(content.encode("utf-8"))
        elif self.is_cloud_output and hasattr(file_path, "write_text"):
            file_path.write_text(content, encoding="utf-8")
        else:
            destination = Path(file_path)
            temporary_path: Path | None = None
            file_descriptor: int | None = None
            for _ in range(10):
                candidate = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
                try:
                    file_descriptor = os.open(
                        candidate,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o666,
                    )
                    temporary_path = candidate
                    break
                except FileExistsError:
                    continue
            if file_descriptor is None or temporary_path is None:
                raise FileExistsError(f"Unable to allocate a unique temporary export path for {destination}")

            try:
                existing_mode = stat.S_IMODE(destination.stat().st_mode) if destination.exists() else None
                if existing_mode is not None and hasattr(os, "fchmod"):
                    os.fchmod(file_descriptor, existing_mode)
                with os.fdopen(file_descriptor, mode, encoding="utf-8", newline="") as handle:
                    file_descriptor = None
                    handle.write(content)
                os.replace(temporary_path, destination)
                temporary_path = None
            finally:
                if file_descriptor is not None:
                    os.close(file_descriptor)
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)

    def _create_file_path(self, filename: str):
        if self.is_cloud_output:
            return self.output_dir / filename
        file_path = self.output_dir / filename
        file_path.parent.mkdir(parents=True, exist_ok=True)
        return file_path

    def export_result(
        self,
        result: ResultLike,
        formats: list[str] | None = None,
    ) -> dict[str, Path]:
        if isinstance(result, BenchmarkResults) and not _has_only_recorded_cost(result):
            try:
                from benchbox.core.cost.integration import add_cost_estimation_to_results

                result = add_cost_estimation_to_results(result)
            except Exception as e:
                logger.debug(f"Cost estimation skipped: {e}")

        if formats is None:
            formats = ["json"]

        exported_files: dict[str, Path] = {}
        failures: list[str] = []

        timestamp = (
            result.timestamp.strftime("%Y%m%d_%H%M%S")
            if hasattr(result, "timestamp") and result.timestamp
            else datetime.now().strftime("%Y%m%d_%H%M%S")
        )

        explicit_name = getattr(result, "output_filename", None)
        filename_base = Path(explicit_name).stem if explicit_name else self._generate_filename_base(result, timestamp)

        for format_name in formats:
            try:
                if format_name == "json":
                    filepath = self._export_json_v2(result, filename_base)
                elif format_name == "csv":
                    filepath = self._export_csv_detailed(result, filename_base)
                elif format_name == "html":
                    filepath = self._export_html_detailed(result, filename_base)
                else:
                    raise ResultExportError(f"Unknown export format: {format_name}")

                exported_files[format_name] = filepath
                self.console.print(f"[green]Exported {format_name.upper()}:[/green] {filepath}")

            except Exception as exc:
                message = f"Failed to export {format_name}: {exc}"
                logger.error(message)
                logging.error(message)
                logging.critical(message)
                self.console.print(f"[red]Failed to export {format_name}: {exc}[/red]")
                failures.append(message)

        if failures:
            raise ResultExportError("; ".join(failures))

        return exported_files

    def _generate_filename_base(self, result: ResultLike, timestamp: str) -> str:
        from benchbox.core.results.filenames import build_result_filename_base

        benchmark_id = getattr(result, "benchmark_id", None) or getattr(result, "benchmark_name", "unknown")
        platform = getattr(result, "platform", "unknown")
        scale_factor = getattr(result, "scale_factor", 1.0)
        exec_id = getattr(result, "execution_id", None)

        mode = None
        exec_ctx = getattr(result, "execution_context", None)
        if isinstance(exec_ctx, dict):
            mode = exec_ctx.get("mode") or exec_ctx.get("execution_mode")

        return build_result_filename_base(
            benchmark_id=str(benchmark_id).lower(),
            scale_factor=scale_factor,
            platform=str(platform).lower(),
            timestamp=timestamp,
            execution_id=exec_id,
            mode=mode,
        )

    def _export_json_v2(self, result: ResultLike, filename_base: str) -> Path:
        payload = build_result_payload(result, sanitize_platform_secrets=self.anonymize)
        metadata = result.execution_metadata or {}
        if metadata.get("loaded_money_state") == EXACT_MONEY:
            payload.setdefault("config", {}).setdefault(MONEY_TYPE_KEY, EXACT_MONEY)

        tuning_payload = self._build_export_tuning_payload(result)
        applied_payload = self._build_export_applied_payload(result)

        if self.anonymize and self.anonymization_manager:
            self._apply_anonymization(payload)
            anonymized = True
        else:
            payload = _redact_usernames(payload)
            anonymized = False

        inline_tuning_artifacts(payload, tuning_payload, applied_payload)

        from benchbox.utils.version import get_package_version

        benchbox_version = get_package_version()

        payload["export"] = {
            "timestamp": datetime.now().isoformat(),
            "tool": self.EXPORTER_NAME,
            "benchbox_version": benchbox_version,
            "anonymized": anonymized,
        }

        try:
            self._validator.validate(payload)
        except SchemaV2ValidationError as e:
            raise ResultExportError(f"Schema validation failed: {e}") from e

        plans = self._build_export_plans_payload(result, payload)
        filepath = self._create_file_path(f"{filename_base}.json")
        json_content = canonical_json_text(self._convert_datetimes_to_iso(payload))
        self._write_file(filepath, json_content)
        if plans:
            plans_path = self._create_file_path(f"{filename_base}.plans.json")
            self._write_file(plans_path, plans_companion_text(plans, drop_platform_metadata=anonymized))
            self.console.print(f"[dim]Exported plans: {plans_path}[/dim]")

        self._record_plan_history(result)

        return filepath

    def _build_export_tuning_payload(self, result: ResultLike) -> dict[str, Any] | None:
        tuning_payload = build_tuning_payload(result)
        if not tuning_payload:
            return None
        if self.anonymize and self.anonymization_manager:
            return self.anonymization_manager.anonymize_tuning_payload(tuning_payload)
        return _redact_usernames(tuning_payload)

    def _build_export_applied_payload(self, result: ResultLike) -> dict[str, Any] | None:
        applied_payload = build_applied_ledger_payload(result)
        if not applied_payload:
            return None
        if self.anonymize and self.anonymization_manager:
            return anonymize_applied_tuning_payload(applied_payload)
        return _redact_usernames(applied_payload)

    def _plan_redaction_roots(self, result: ResultLike) -> list[str]:
        roots = [str(self.output_dir)] if isinstance(self.output_dir, Path) else []
        platform_info = getattr(result, "platform_info", None)
        working_dir = platform_info.get("working_dir") if isinstance(platform_info, dict) else None
        if isinstance(working_dir, str) and working_dir:
            roots.append(working_dir)
        return roots

    def _build_export_plans_payload(self, result: ResultLike, primary: dict[str, Any]) -> dict[str, Any] | None:
        plans = build_plans_payload(result)
        if not self.anonymize or not self.anonymization_manager:
            return plans
        if unanonymized_plans_findings(primary, primary=primary):
            raise ResultExportError("Primary failed the public plan diagnostic check")
        if not plans:
            return None
        public = public_plans_payload(plans, self._plan_redaction_roots(result), primary=primary)
        if unanonymized_plans_findings(public, primary=primary):
            raise ResultExportError("Companion failed the public plan diagnostic check")
        return public

    def _record_plan_history(self, result: ResultLike) -> None:
        if not self.plan_history_dir:
            return
        try:
            from benchbox.core.query_plans.history import PlanHistory

            PlanHistory(self.plan_history_dir).add_run(result)
        except Exception as exc:
            logger.warning(f"Failed to record plan history: {exc}")

    def _apply_anonymization(self, payload: dict[str, Any]) -> None:
        if not self.anonymization_manager:
            return

        anonymized_payload = self.anonymization_manager.anonymize_result_payload(payload)
        payload.clear()
        payload.update(anonymized_payload)

    def _convert_datetimes_to_iso(self, obj: Any) -> Any:
        if isinstance(obj, datetime):
            return obj.isoformat()
        if isinstance(obj, dict):
            return {key: self._convert_datetimes_to_iso(value) for key, value in obj.items()}
        if isinstance(obj, list):
            return [self._convert_datetimes_to_iso(item) for item in obj]
        return obj

    def _export_csv_detailed(self, result: ResultLike, filename_base: str) -> Path:
        filepath = self._create_file_path(f"{filename_base}.csv")

        headers = [
            "query_id",
            "execution_time_ms",
            "rows_returned",
            "status",
            "error_message",
            "iteration",
            "stream",
            "class",
            "label",
            "run_type",
        ]
        outcome_columns = list(outcome_words(outcome_for_result(result)))

        def _query_exec_time_ms(query: dict[str, Any]) -> float:
            exec_time_ms = query.get("execution_time_ms")
            if exec_time_ms is not None:
                return float(exec_time_ms)
            exec_time_seconds = query.get("execution_time_seconds")
            if exec_time_seconds is not None:
                return float(exec_time_seconds) * 1000.0
            return 0.0

        if self.is_cloud_output:
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(headers)

            for query in self._iter_query_results(result):
                writer.writerow(
                    [
                        query.get("query_id", ""),
                        _query_exec_time_ms(query),
                        query.get("rows_returned", 0),
                        query.get("status", "UNKNOWN"),
                        self._anonymize_free_text(query.get("error_message", "")),
                        query.get("iteration", ""),
                        query.get("stream_id", ""),
                        *outcome_columns,
                        query.get("run_type", ""),
                    ]
                )

            self._write_file(filepath, buffer.getvalue())
            buffer.close()
            return filepath

        with open(filepath, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)

            for query in self._iter_query_results(result):
                writer.writerow(
                    [
                        query.get("query_id", ""),
                        _query_exec_time_ms(query),
                        query.get("rows_returned", 0),
                        query.get("status", "UNKNOWN"),
                        self._anonymize_free_text(query.get("error") or query.get("error_message", "")),
                        query.get("iteration", ""),
                        query.get("stream_id", ""),
                        *outcome_columns,
                        query.get("run_type", ""),
                    ]
                )

        return filepath

    def _export_html_detailed(self, result: ResultLike, filename_base: str) -> Path:
        filepath = self._create_file_path(f"{filename_base}.html")

        benchmark_name = html_escape(str(getattr(result, "benchmark_name", "Unknown Benchmark")), quote=True)
        execution_id = html_escape(str(getattr(result, "execution_id", "")), quote=True)
        timestamp = getattr(result, "timestamp", datetime.now())
        timestamp_text = html_escape(timestamp.isoformat() if timestamp else "N/A", quote=True)
        duration = getattr(result, "duration_seconds", 0.0)
        scale_factor = html_escape(str(getattr(result, "scale_factor", 1.0)), quote=True)
        platform = html_escape(str(getattr(result, "platform", "Unknown")), quote=True)

        total_queries, successful_queries = self._count_queries(result)
        failed_queries = max(total_queries - successful_queries, 0)

        if isinstance(result, BenchmarkResults):
            total_time = result.total_execution_time
            avg_time = result.average_query_time
        else:
            successes = [
                (
                    query.get("execution_time_ms")
                    if query.get("execution_time_ms") is not None
                    else (
                        float(query.get("execution_time_seconds")) * 1000.0
                        if query.get("execution_time_seconds") is not None
                        else 0
                    )
                )
                for query in self._iter_query_results(result)
                if query.get("status") == "SUCCESS"
            ]
            total_time = sum(successes) / 1000 if successes else 0.0
            avg_time = (total_time / len(successes)) if successes else 0.0

        html_content = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8" />
    <title>BenchBox Results - {benchmark_name}</title>
    <style>
        body {{ font-family: system-ui, -apple-system, sans-serif; margin: 20px; background: #f5f5f5; }}
        .container {{ max-width: 1200px; margin: 0 auto; background: white; padding: 24px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
        h1 {{ color: #1a1a1a; margin-bottom: 8px; }}
        .meta {{ color: #666; font-size: 0.9em; margin-bottom: 24px; }}
        .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 16px; margin-bottom: 24px; }}
        .stat {{ background: #f8f9fa; padding: 16px; border-radius: 6px; text-align: center; }}
        .stat-value {{ font-size: 1.5em; font-weight: 600; color: #1a1a1a; }}
        .stat-label {{ font-size: 0.85em; color: #666; }}
        table {{ border-collapse: collapse; width: 100%; margin-top: 16px; }}
        th, td {{ border: 1px solid #e5e5e5; padding: 10px 12px; text-align: left; }}
        th {{ background: #f8f9fa; font-weight: 500; }}
        .success {{ color: #22863a; }}
        .failed {{ color: #cb2431; }}
    </style>
</head>
<body>
    <div class="container">
        <h1>{benchmark_name}</h1>
        <div class="meta">
            <strong>Platform:</strong> {platform} |
            <strong>Scale:</strong> {scale_factor} |
            <strong>Run:</strong> {execution_id} |
            <strong>Time:</strong> {timestamp_text}
        </div>
        <div class="stats">
            <div class="stat">
                <div class="stat-value">{total_queries}</div>
                <div class="stat-label">Total Queries</div>
            </div>
            <div class="stat">
                <div class="stat-value success">{successful_queries}</div>
                <div class="stat-label">Passed</div>
            </div>
            <div class="stat">
                <div class="stat-value failed">{failed_queries}</div>
                <div class="stat-label">Failed</div>
            </div>
            <div class="stat">
                <div class="stat-value">{duration:.2f}s</div>
                <div class="stat-label">Duration</div>
            </div>
            <div class="stat">
                <div class="stat-value">{total_time:.3f}s</div>
                <div class="stat-label">Query Time</div>
            </div>
            <div class="stat">
                <div class="stat-value">{avg_time * 1000:.1f}ms</div>
                <div class="stat-label">Avg Query</div>
            </div>
        </div>
        <h2>Query Results</h2>
        <table>
            <tr><th>Query</th><th>Time (ms)</th><th>Rows</th><th>Status</th><th>Error</th></tr>
            {"".join(self._render_query_row(self._anonymize_query_row(query)) for query in self._iter_query_results(result))}
        </table>
        <p style="margin-top: 24px; color: #666; font-size: 0.85em;">
            Generated by BenchBox v2.0 at {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        </p>
    </div>
</body>
</html>"""

        self._write_file(filepath, html_content)
        return filepath

    def _count_queries(self, result: ResultLike) -> tuple[int, int]:
        successful = 0
        total = 0
        for query in self._iter_query_results(result):
            total += 1
            if query.get("status") == "SUCCESS":
                successful += 1
        return total, successful

    def _render_query_row(self, query: dict[str, Any]) -> str:
        status = query.get("status", "UNKNOWN")
        status_class = "success" if status == "SUCCESS" else "failed"
        exec_time_ms = query.get("execution_time_ms")
        exec_time_seconds = query.get("execution_time_seconds")
        if exec_time_ms is None and exec_time_seconds is not None:
            exec_time_ms = float(exec_time_seconds) * 1000.0

        time_display = f"{exec_time_ms:.1f}" if exec_time_ms is not None else ""
        query_id = html_escape(str(query.get("query_id", "")), quote=True)
        rows_returned = html_escape(str(query.get("rows_returned", "")), quote=True)
        status_text = html_escape(str(status), quote=True)
        error_text = html_escape(str(query.get("error") or query.get("error_message", "") or ""), quote=True)

        return (
            "<tr>"
            f"<td>{query_id}</td>"
            f"<td>{html_escape(time_display, quote=True)}</td>"
            f"<td>{rows_returned}</td>"
            f"<td class='{status_class}'>{status_text}</td>"
            f"<td>{error_text}</td>"
            "</tr>"
        )

    def _anonymize_query_row(self, query: dict[str, Any]) -> dict[str, Any]:
        if not (self.anonymize and self.anonymization_manager):
            return query
        scrubbed = dict(query)
        for key in ("error", "error_message"):
            if scrubbed.get(key):
                scrubbed[key] = self._anonymize_free_text(scrubbed[key])
        return scrubbed

    def _anonymize_free_text(self, value: Any) -> Any:
        if not (self.anonymize and self.anonymization_manager) or not value:
            return value
        return self.anonymization_manager.anonymize_result_payload({"error_message": value})["error_message"]

    def _iter_query_results(self, result: ResultLike) -> Iterable[dict[str, Any]]:
        if isinstance(result, BenchmarkResults):
            for query in result.query_results or []:
                yield query
        else:
            for query in getattr(result, "query_results", []) or []:
                if isinstance(query, dict):
                    yield query

    def list_results(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []

        for json_file in self.output_dir.glob("*.json"):
            if json_file.name.endswith(NON_RESULT_SUFFIXES) or json_file.name.endswith(".submission.json"):
                continue

            try:
                with open(json_file, encoding="utf-8") as handle:
                    data = json.load(handle)

                version = result_schema_version_value(data)
                if not is_loader_supported_result_schema(data):
                    continue

                results.append(
                    {
                        "file": json_file,
                        "version": version,
                        "benchmark": data.get("benchmark", {}).get("name", "Unknown"),
                        "platform": data.get("platform", {}).get("name", "Unknown"),
                        "scale_factor": data.get("benchmark", {}).get("scale_factor", 1.0),
                        "execution_id": data.get("run", {}).get("id", ""),
                        "timestamp": data.get("run", {}).get("timestamp", ""),
                        "duration": data.get("run", {}).get("total_duration_ms", 0) / 1000,
                        "queries": data.get("summary", {}).get("queries", {}).get("total", 0),
                        "status": data.get("summary", {}).get("validation", "unknown"),
                    }
                )

            except Exception as exc:
                logger.debug("Could not read %s: %s", json_file, exc)

        return sorted(results, key=lambda item: item["timestamp"], reverse=True)

    def show_results_summary(self) -> None:
        results = self.list_results()
        if not results:
            self.console.print("[yellow]No exported results found[/yellow]")
            return

        self.console.print(f"\n[bold]Exported Results ({len(results)} total)[/bold]")
        self.console.print(f"Output directory: [cyan]{self.output_dir}[/cyan]")

        from rich.table import Table

        table = Table()
        table.add_column("Benchmark", style="green")
        table.add_column("Platform", style="blue")
        table.add_column("Timestamp", style="dim")
        table.add_column("Duration", style="yellow")
        table.add_column("Queries", style="cyan")
        table.add_column("Version", style="dim")

        for result in results[:10]:
            duration_str = f"{result['duration']:.2f}s"
            timestamp_str = str(result["timestamp"])[:19].replace("T", " ")
            table.add_row(
                result["benchmark"],
                result.get("platform", ""),
                timestamp_str,
                duration_str,
                str(result["queries"]),
                result.get("version", ""),
            )

        self.console.print(table)

        if len(results) > 10:
            self.console.print(f"\n[dim]... and {len(results) - 10} more results[/dim]")

    @staticmethod
    def _result_version(data: dict[str, Any]) -> Any:
        return data.get("result_schema_version") or data.get("version") or "unknown"

    def load_result_from_file(self, filepath: Path) -> dict[str, Any] | None:
        try:
            with open(filepath, encoding="utf-8") as handle:
                data = json.load(handle)

            version = self._result_version(data)
            return {"data": data, "version": version, "result_schema_version": version, "filepath": filepath}

        except Exception as exc:
            logger.error("Failed to load result from %s: %s", filepath, exc)
            return None

    @staticmethod
    def _check_generation_compatibility(baseline_data: dict[str, Any], current_data: dict[str, Any]) -> dict[str, Any]:
        outcome: dict[str, Any] = {"status": "compatible", "compatible": True, "warning": None}

        def _provenance(data: dict[str, Any]) -> dict[str, Any]:
            benchmark = data.get("benchmark") if isinstance(data, dict) else None
            if not isinstance(benchmark, dict):
                return {"data_generation_version": None, "data_generation_hash": None}
            return {
                "data_generation_version": benchmark.get("data_generation_version"),
                "data_generation_hash": benchmark.get("data_generation_hash"),
            }

        baseline_prov = _provenance(baseline_data)
        current_prov = _provenance(current_data)
        outcome["baseline"] = baseline_prov
        outcome["current"] = current_prov
        baseline_version = baseline_prov["data_generation_version"]
        current_version = current_prov["data_generation_version"]
        baseline_hash = baseline_prov["data_generation_hash"]
        current_hash = current_prov["data_generation_hash"]
        if baseline_version is None or current_version is None:
            outcome["status"] = "unknown"
            outcome["compatible"] = None
            outcome["warning"] = (
                "One or both results predate data-generation stamping; "
                "generation compatibility is unknown. Timing deltas may reflect dataset differences."
            )
            return outcome
        if baseline_version != current_version:
            outcome["status"] = "incompatible"
            outcome["compatible"] = False
            outcome["warning"] = (
                "Results were generated from different data generations "
                f"(baseline version={baseline_version}, current version={current_version}); "
                "timing deltas may reflect dataset differences rather than performance changes."
            )
            return outcome
        if baseline_hash is None or current_hash is None:
            outcome["status"] = "unknown"
            outcome["compatible"] = None
            outcome["warning"] = (
                f"Both results carry data-generation version {baseline_version}, but at least one "
                "is missing its base-constants fingerprint; generation compatibility is unknown. "
                "Timing deltas may reflect dataset differences."
            )
            return outcome
        if baseline_hash != current_hash:
            outcome["status"] = "incompatible"
            outcome["compatible"] = False
            outcome["warning"] = (
                f"Both results carry data-generation version {baseline_version}, but their "
                f"base-constants fingerprints differ ({str(baseline_hash)[:12]}… vs "
                f"{str(current_hash)[:12]}…): the generator specs likely changed without a "
                "version bump. Timing deltas may reflect dataset differences rather than "
                "performance changes."
            )
        return outcome

    @classmethod
    def _check_run_compatibility(cls, baseline_data: dict[str, Any], current_data: dict[str, Any]) -> dict[str, Any]:
        from benchbox.core.results.power_stream_policy import check_power_stream_compatibility
        from benchbox.core.results.query_workload_policy import check_query_workload_compatibility

        outcome = cls._check_generation_compatibility(baseline_data, current_data)
        power = check_power_stream_compatibility(baseline_data, current_data)
        outcome["power_stream"] = power
        if power["status"] != "compatible":
            if power["status"] == "incompatible" or outcome["status"] == "compatible":
                outcome["status"] = power["status"]
                outcome["compatible"] = power["compatible"]
            outcome["warning"] = " ".join(w for w in (outcome["warning"], power["warning"]) if w)
        workload = check_query_workload_compatibility(baseline_data, current_data)
        if workload["separated_queries"]:
            outcome["query_workload"] = workload
            if outcome["status"] == "compatible":
                outcome["status"] = workload["status"]
            outcome["warning"] = " ".join(w for w in (outcome["warning"], workload["warning"]) if w)
        return outcome

    @staticmethod
    def _normalized_status(query: dict[str, Any] | None) -> str:
        return str((query or {}).get("status") or "").strip().upper()

    @staticmethod
    def _is_failed_query_status(status: str | None) -> bool:
        return is_failed_query_status(status)

    @staticmethod
    def _failed_query_entry(
        query_id: str, baseline_query: dict[str, Any] | None, current_query: dict[str, Any]
    ) -> dict[str, Any] | None:
        current_status = current_query.get("status")
        current_time = current_query.get("execution_time_ms")
        if ResultExporter._normalized_status(current_query) == "SKIPPED":
            if baseline_query is None or ResultExporter._normalized_status(baseline_query) == "SKIPPED":
                return None
            reason = "skipped in current run; ran in baseline"
        elif ResultExporter._is_failed_query_status(current_status):
            reason = f"status={current_status}"
        elif current_time is None:
            reason = "missing_execution_time"
        else:
            return None
        return {
            "query_id": query_id,
            "baseline_time_ms": baseline_query.get("execution_time_ms") if baseline_query is not None else None,
            "current_time_ms": current_time,
            "status": current_status,
            "reason": reason,
        }

    @staticmethod
    def _missing_query_entry(query_id: str, baseline_query: dict[str, Any]) -> dict[str, Any]:
        return {
            "query_id": query_id,
            "baseline_time_ms": baseline_query.get("execution_time_ms"),
            "baseline_status": baseline_query.get("status"),
        }

    @staticmethod
    def _transition_entry(
        query_id: str,
        transition: dict[str, Any],
        baseline_query: dict[str, Any] | None,
        current_query: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "query_id": query_id,
            "baseline_revision": transition["baseline_revision"],
            "current_revision": transition["current_revision"],
            "baseline_time_ms": (baseline_query.get("execution_time_ms") or 0) if baseline_query is not None else None,
            "current_time_ms": (current_query.get("execution_time_ms") or 0) if current_query is not None else None,
            "reason": transition["reason"],
        }

    @staticmethod
    def _comparison_benchmark_id(baseline_data: dict[str, Any], current_data: dict[str, Any]) -> Any:
        for data in (baseline_data, current_data):
            benchmark = data.get("benchmark") if isinstance(data, dict) else None
            if isinstance(benchmark, dict) and (benchmark.get("id") or benchmark.get("name")):
                return benchmark.get("id") or benchmark.get("name")
        return None

    @staticmethod
    def _compare_query_maps(
        baseline_data: dict[str, Any],
        current_data: dict[str, Any],
        baseline_queries: dict[str, dict[str, Any]],
        current_queries: dict[str, dict[str, Any]],
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        dict[str, dict[str, Any]],
    ]:
        from benchbox.core.results.query_workload_policy import (
            canonical_query_revision_key,
            find_query_revision_transitions,
            match_query_transition,
        )

        transitions = find_query_revision_transitions(baseline_data, current_data)
        benchmark_id = ResultExporter._comparison_benchmark_id(baseline_data, current_data)
        query_comparisons: list[dict[str, Any]] = []
        incomparable_queries: list[dict[str, Any]] = []
        missing_queries: list[dict[str, Any]] = []
        failed_queries: list[dict[str, Any]] = []
        handled_transition_keys: set[str] = set()
        baseline_by_canonical = {
            canonical_query_revision_key(benchmark_id, qid): q for qid, q in baseline_queries.items()
        }
        current_by_canonical = {
            canonical_query_revision_key(benchmark_id, qid): q for qid, q in current_queries.items()
        }

        for query_id, baseline_query in baseline_queries.items():
            transition = match_query_transition(transitions, benchmark_id, query_id)
            if transition is not None:
                canonical_key = canonical_query_revision_key(benchmark_id, query_id)
                handled_transition_keys.add(canonical_key)
                current_query = current_by_canonical.get(canonical_key)
                incomparable_queries.append(
                    ResultExporter._transition_entry(query_id, transition, baseline_query, current_query)
                )
            else:
                current_query = current_queries.get(query_id)
            if current_query is None:
                missing_queries.append(ResultExporter._missing_query_entry(query_id, baseline_query))
                continue
            failed_entry = ResultExporter._failed_query_entry(query_id, baseline_query, current_query)
            if failed_entry is not None:
                failed_queries.append(failed_entry)
                continue
            if transition is not None:
                continue

            baseline_time = baseline_query.get("execution_time_ms")
            current_time = current_query["execution_time_ms"]
            status = ResultExporter._normalized_status(baseline_query)
            if baseline_time is None or status == "SKIPPED" or ResultExporter._is_failed_query_status(status):
                incomparable_queries.append(
                    {
                        "query_id": query_id,
                        "baseline_status": status,
                        "baseline_time_ms": baseline_time,
                        "current_time_ms": current_time,
                        "reason": f"Baseline status: {status}; no comparable timing",
                    }
                )
                continue
            change = ((current_time - baseline_time) / baseline_time * 100) if baseline_time else 0
            query_comparisons.append(
                {
                    "query_id": query_id,
                    "baseline_time_ms": baseline_time,
                    "current_time_ms": current_time,
                    "change_percent": round(change, 2),
                    "improved": current_time < baseline_time,
                }
            )

        for query_id, current_query in current_queries.items():
            transition = match_query_transition(transitions, benchmark_id, query_id)
            baseline_query = None
            if transition is not None:
                canonical_key = canonical_query_revision_key(benchmark_id, query_id)
                if canonical_key in handled_transition_keys:
                    continue
                handled_transition_keys.add(canonical_key)
                baseline_query = baseline_by_canonical.get(canonical_key)
                incomparable_queries.append(
                    ResultExporter._transition_entry(query_id, transition, baseline_query, current_query)
                )
            elif query_id in baseline_queries:
                continue
            failed_entry = ResultExporter._failed_query_entry(query_id, baseline_query, current_query)
            if failed_entry is not None:
                failed_queries.append(failed_entry)

        return query_comparisons, incomparable_queries, missing_queries, failed_queries, transitions

    @staticmethod
    def _performance_changes(perf_baseline: dict[str, Any], perf_current: dict[str, Any]) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        for metric in ("total_execution_time", "average_query_time"):
            if metric in perf_baseline and metric in perf_current:
                baseline_value = perf_baseline[metric]
                current_value = perf_current[metric]
                change = ((current_value - baseline_value) / baseline_value * 100) if baseline_value else 0
                changes[metric] = {
                    "baseline": baseline_value,
                    "current": current_value,
                    "change_percent": round(change, 2),
                    "improved": current_value < baseline_value,
                }
        return changes

    def compare_results(
        self,
        baseline_path: Path,
        current_path: Path,
        *,
        loaded_data: tuple[dict[str, Any], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if loaded_data is None:
            baseline_result = self.load_result_from_file(baseline_path)
            current_result = self.load_result_from_file(current_path)

            if not baseline_result or not current_result:
                return {
                    "error": "Failed to load one or both result files",
                    "baseline_loaded": bool(baseline_result),
                    "current_loaded": bool(current_result),
                }
            loaded_data = (baseline_result["data"], current_result["data"])

        for data in loaded_data:
            if is_legacy_tpcdi_bundle(data):
                return {
                    "error": LEGACY_TPCDI_REFUSAL,
                    "error_code": "VALIDATION_ERROR",
                    "details": {"benchmark": "tpcdi", "legacy": True},
                }

        baseline_data, current_data = loaded_data
        mode_differences = bundle_mode_differences(baseline_data, current_data)
        if mode_differences:
            return {
                "error": str(IncomparableModesError(mode_differences)),
                "error_code": "VALIDATION_ERROR",
                "details": {"differences": mode_differences},
            }
        baseline_version = self._result_version(baseline_data)
        current_version = self._result_version(current_data)

        perf_baseline = self._extract_performance_metrics(baseline_data)
        perf_current = self._extract_performance_metrics(current_data)
        comparison: dict[str, Any] = {
            "baseline_file": baseline_path.name if self.anonymize else str(baseline_path),
            "current_file": current_path.name if self.anonymize else str(current_path),
            "baseline_version": baseline_version,
            "current_version": current_version,
            "generation_compatibility": self._check_run_compatibility(baseline_data, current_data),
            "tuning_compatibility": check_tuning_compatibility(baseline_data, current_data),
            "scale_compatibility": check_scale_compatibility(baseline_data, current_data),
            "performance_changes": self._performance_changes(perf_baseline, perf_current),
            "query_comparisons": [],
        }

        if recall := vector_recall_comparison(baseline_data, current_data):
            comparison["vector_recall"] = recall

        baseline_queries = self._extract_query_map(baseline_data)
        current_queries = self._extract_query_map(current_data)
        query_comparisons, incomparable_queries, missing_queries, failed_queries, transitions = (
            self._compare_query_maps(baseline_data, current_data, baseline_queries, current_queries)
        )
        comparison["query_comparisons"] = query_comparisons
        if self._comparison_benchmark_id(baseline_data, current_data) == "tpchavoc":
            current_only = sorted(current_queries.keys() - baseline_queries.keys())
            if current_only:
                comparison["current_only_queries"] = current_only
        if missing_queries:
            comparison["missing_queries"] = missing_queries
        if failed_queries:
            comparison["failed_queries"] = failed_queries

        if incomparable_queries:
            comparison["incomparable_queries"] = incomparable_queries
        if (
            transitions
            or {len(baseline_queries), len(current_queries)} != {len(query_comparisons)}
            or perf_baseline["timed_runs"] != perf_current["timed_runs"]
        ):
            comparison["performance_changes"] = self._comparable_performance_changes(query_comparisons)

        if comparison["query_comparisons"] or incomparable_queries or missing_queries or failed_queries:
            improved = len([q for q in comparison["query_comparisons"] if q["improved"]])
            regressed = len(
                [q for q in comparison["query_comparisons"] if not q["improved"] and q["change_percent"] > 0]
            )
            summary: dict[str, Any] = {
                "total_queries_compared": len(comparison["query_comparisons"]),
                "improved_queries": improved,
                "regressed_queries": regressed,
                "unchanged_queries": len(comparison["query_comparisons"]) - improved - regressed,
                "overall_assessment": self._assess_performance_change(comparison["performance_changes"]),
            }
            if incomparable_queries:
                summary["separated_queries"] = len(incomparable_queries)
            if missing_queries:
                summary["missing_queries"] = len(missing_queries)
            if failed_queries:
                summary["failed_queries"] = len(failed_queries)
            comparison["summary"] = summary

        return comparison

    @staticmethod
    def _comparable_performance_changes(query_comparisons: list[dict[str, Any]]) -> dict[str, Any]:
        if not query_comparisons:
            return {}
        comparable_count = len(query_comparisons)
        base_total_s = sum(q["baseline_time_ms"] for q in query_comparisons) / 1000
        curr_total_s = sum(q["current_time_ms"] for q in query_comparisons) / 1000
        recomputed = {
            "total_execution_time": (base_total_s, curr_total_s),
            "average_query_time": (base_total_s / comparable_count, curr_total_s / comparable_count),
        }
        changes: dict[str, Any] = {}
        for metric, (baseline_value, current_value) in recomputed.items():
            change = ((current_value - baseline_value) / baseline_value * 100) if baseline_value else 0
            changes[metric] = {
                "baseline": baseline_value,
                "current": current_value,
                "change_percent": round(change, 2),
                "improved": current_value < baseline_value,
            }
        return changes

    @staticmethod
    def _missing_failed_html(comparison: dict[str, Any]) -> str:
        missing_queries = comparison.get("missing_queries", [])
        failed_queries = comparison.get("failed_queries", [])
        current_only = comparison.get("current_only_queries", [])
        if not missing_queries and not failed_queries and not current_only:
            return ""
        rows = (
            [
                f"<tr><td>{html_escape(str(q['query_id']), quote=True)}</td><td>missing</td><td>absent from current run</td></tr>"
                for q in missing_queries
            ]
            + [
                f"<tr><td>{html_escape(str(key), quote=True)}</td><td>missing</td><td>absent from baseline</td></tr>"
                for key in current_only
            ]
            + [
                f"<tr><td>{html_escape(str(q['query_id']), quote=True)}</td><td>failed</td>"
                f"<td>{html_escape(str(q.get('reason') or q.get('status') or 'failed'), quote=True)}</td></tr>"
                for q in failed_queries
            ]
        )
        return (
            "<h2>Missing or Failed Queries</h2><table><tr><th>Query</th><th>Kind</th><th>Detail</th></tr>"
            + "".join(rows)
            + "</table>"
        )

    def _extract_performance_metrics(self, data: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_result_dict(data)
        times = [ms for runs in representative_query_runs(normalized.queries).values() for ms in runs]
        total_ms = sum(times) if times else normalized.total_time_ms or 0
        average_ms = total_ms / len(times) if times else normalized.avg_time_ms or 0
        return {
            "total_queries": normalized.total_queries,
            "successful_queries": normalized.passed_queries,
            "failed_queries": normalized.failed_queries,
            "timed_runs": len(times),
            "total_execution_time": total_ms / 1000,
            "average_query_time": average_ms / 1000,
        }

    def _extract_query_map(self, data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        from benchbox.core.results.query_normalizer import normalize_query_id

        normalized = normalize_result_dict(data)
        extracted: dict[str, dict[str, Any]] = {}

        def query_key(query: NormalizedQuery) -> str:
            return normalize_query_id(query.query_id) if normalized.benchmark_id == "tpchavoc" else query.query_id

        for q in normalized.queries:
            key = query_key(q)
            existing = extracted.get(key)
            if existing is not None and self._is_failed_query_status(existing.get("status")):
                continue
            extracted[key] = {
                "query_id": key,
                "execution_time_ms": q.execution_time_ms,
                "rows_returned": q.rows_returned,
                "status": q.status,
            }
        for key, time_ms in representative_query_times(normalized.queries, query_key).items():
            if not self._is_failed_query_status(extracted[key]["status"]):
                extracted[key]["execution_time_ms"] = time_ms
        return extracted

    def _assess_performance_change(self, performance_changes: dict[str, Any]) -> str:
        if not performance_changes:
            return "no_data"

        time_metrics = ["total_execution_time", "average_query_time"]
        time_changes = [performance_changes[m]["change_percent"] for m in time_metrics if m in performance_changes]

        if not time_changes:
            return "unknown"

        avg_change = sum(time_changes) / len(time_changes)

        if avg_change < -10:
            return "significant_improvement"
        if avg_change < -5:
            return "improvement"
        if avg_change > 10:
            return "significant_regression"
        if avg_change > 5:
            return "regression"
        return "no_significant_change"

    def export_comparison_report(
        self,
        comparison: dict[str, Any],
        output_path: PathLike | None = None,
    ) -> PathLike:
        if output_path is None:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = self.output_dir / f"comparison_report_{timestamp}.html"

        summary = comparison.get("summary", {})
        performance_changes = comparison.get("performance_changes", {})
        query_comparisons = comparison.get("query_comparisons", [])
        total_queries_compared = html_escape(str(summary.get("total_queries_compared", 0)), quote=True)
        improved_queries = html_escape(str(summary.get("improved_queries", 0)), quote=True)
        regressed_queries = html_escape(str(summary.get("regressed_queries", 0)), quote=True)
        unchanged_queries = html_escape(str(summary.get("unchanged_queries", 0)), quote=True)

        def _fmt_ms(value: Any) -> str:
            return f"{value:.1f}" if value is not None else "n/a"

        incomparable_queries = comparison.get("incomparable_queries", [])
        incomparable_html = (
            "<h2>Separated Queries</h2>"
            "<table><tr><th>Query</th><th>Baseline Revision</th><th>Baseline (ms)</th>"
            "<th>Current Revision</th><th>Current (ms)</th><th>Reason</th></tr>"
            + "".join(
                f"<tr><td>{html_escape(str(q['query_id']), quote=True)}</td>"
                f"<td>{html_escape(str(q.get('baseline_revision') or 'unspecified'), quote=True)}</td>"
                f"<td>{_fmt_ms(q.get('baseline_time_ms'))}</td>"
                f"<td>{html_escape(str(q.get('current_revision') or 'unspecified'), quote=True)}</td>"
                f"<td>{_fmt_ms(q.get('current_time_ms'))}</td>"
                f"<td>{html_escape(str(q.get('reason') or ''), quote=True)}</td></tr>"
                for q in incomparable_queries
            )
            + "</table>"
            if incomparable_queries
            else ""
        )

        html_content = f"""<!DOCTYPE html>
<html>
<head>
    <title>BenchBox Comparison Report</title>
    <style>
        body {{ font-family: system-ui, sans-serif; margin: 20px; background: #f5f5f5; }}
        .container {{ max-width: 1200px; margin: 0 auto; background: white; padding: 24px; border-radius: 8px; }}
        .header {{ background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 20px; border-radius: 8px; margin-bottom: 20px; }}
        .summary {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 16px; margin-bottom: 24px; }}
        .metric {{ padding: 16px; border-radius: 8px; text-align: center; }}
        .metric.improved {{ background: #d4edda; border: 1px solid #c3e6cb; }}
        .metric.regressed {{ background: #f8d7da; border: 1px solid #f5c6cb; }}
        .metric.neutral {{ background: #f8f9fa; border: 1px solid #e9ecef; }}
        .metric h3 {{ margin: 0; font-size: 0.85em; text-transform: uppercase; color: #666; }}
        .metric p {{ margin: 8px 0 0 0; font-size: 1.4em; font-weight: bold; }}
        table {{ border-collapse: collapse; width: 100%; margin-top: 16px; }}
        th, td {{ border: 1px solid #e5e5e5; padding: 10px 12px; }}
        th {{ background: #f8f9fa; font-weight: 500; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>Performance Comparison Report</h1>
            <p>Generated: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</p>
        </div>
        {_comparison_notices_html(comparison)}
        <div class="summary">
            <div class="metric neutral">
                <h3>Queries Compared</h3>
                <p>{total_queries_compared}</p>
            </div>
            <div class="metric improved">
                <h3>Improved</h3>
                <p>{improved_queries}</p>
            </div>
            <div class="metric regressed">
                <h3>Regressed</h3>
                <p>{regressed_queries}</p>
            </div>
            <div class="metric neutral">
                <h3>Unchanged</h3>
                <p>{unchanged_queries}</p>
            </div>
        </div>
        <h2>Performance Changes</h2>
        <ul>
            {
            "".join(
                f"<li>{html_escape(str(metric).replace('_', ' ').title(), quote=True)}: {vals['change_percent']:+.1f}% "
                f"({'Improved' if vals['improved'] else 'Regressed'})</li>"
                for metric, vals in performance_changes.items()
            )
        }
        </ul>
        <h2>Query Details</h2>
        <table>
            <tr><th>Query</th><th>Baseline (ms)</th><th>Current (ms)</th><th>Change</th><th>Status</th></tr>
            {
            "".join(
                f"<tr><td>{html_escape(str(q['query_id']), quote=True)}</td><td>{q['baseline_time_ms']:.1f}</td>"
                f"<td>{q['current_time_ms']:.1f}</td><td>{q['change_percent']:+.1f}%</td>"
                f"<td>{'Improved' if q['improved'] else 'Regressed'}</td></tr>"
                for q in query_comparisons
            )
        }
        </table>
        {self._missing_failed_html(comparison)}{incomparable_html}
    </div>
</body>
</html>"""

        self._write_file(output_path, html_content)
        return output_path
