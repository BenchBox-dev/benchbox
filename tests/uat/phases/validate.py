from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

from benchbox.cli.commands.publish import _redacted_publish_source
from benchbox.core.results import corpus_rule
from benchbox.core.results.submit_classification import PUBLIC_REFUSAL_REASONS
from benchbox.validation.bundle import (
    ValidationResult,
    discover_bundles,
    validate_bundles,
)
from tests.uat.phases import PhaseResult
from tests.uat.phases.report import atomic_write_text

TSV_HEADER = "platform\tbenchmark\tscale\tresult_path\tvalidator_status\terror_count\twarning_count\tfirst_error"


@dataclass(frozen=True)
class ValidateResult(PhaseResult):
    rollup_tsv_path: Path
    clean_count: int
    advisory_count: int
    warning_count: int
    error_count: int
    refused_count: int
    total: int
    clean_rate: float
    floor: float
    floor_breached: bool

    def exit_code(self) -> int:
        if self.aborted:
            return 2
        if self.floor_breached:
            return 1
        return 0


@dataclass(frozen=True)
class _RollupRow:
    platform: str
    benchmark: str
    scale: str
    result_path: str
    validator_status: str
    error_count: int
    warning_count: int
    first_error: str

    def to_tsv(self) -> str:
        output = StringIO()
        csv.writer(output, delimiter="\t").writerow(
            [
                _tsv_text(self.platform),
                _tsv_text(self.benchmark),
                _tsv_text(self.scale),
                self.result_path,
                self.validator_status,
                str(self.error_count),
                str(self.warning_count),
                _tsv_text(self.first_error),
            ]
        )
        return output.getvalue().removesuffix("\r\n")


def _tsv_text(value: str) -> str:
    return _bounded_text(value, 16_384).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _bounded_text(value: str, limit: int) -> str:
    return value if len(value) <= limit else f"{value[: limit - 3]}..."


def run_validate(
    results_dir: Path | Sequence[Path],
    *,
    output_tsv: Path,
    floor: float = 0.80,
    release_gate_runtime_envelopes: bool = False,
) -> ValidateResult:
    output_tsv.parent.mkdir(parents=True, exist_ok=True)
    bundle_paths = _bundle_paths(results_dir)
    if bundle_paths is None:
        return _aborted_validate_result(output_tsv, floor=floor, reason=f"results path not found: {results_dir}")

    rows = _build_rows(bundle_paths, release_gate_runtime_envelopes=release_gate_runtime_envelopes)
    atomic_write_text(output_tsv, _render_tsv(rows))
    return _result_from_rows(output_tsv, rows, floor=floor)


def _bundle_paths(results_dir: Path | Sequence[Path]) -> list[Path] | None:
    if isinstance(results_dir, Path):
        if not results_dir.exists():
            return None
        if results_dir.is_dir():
            return discover_bundles(results_dir)
        return [results_dir]
    return list(results_dir)


def _build_rows(bundle_paths: Sequence[Path], *, release_gate_runtime_envelopes: bool) -> list[_RollupRow]:
    rows: list[_RollupRow] = []
    for bundle_path in bundle_paths:
        platform, benchmark, scale, refusal = _read_bundle_metadata(bundle_path)

        if refusal in _UNOFFICIAL_REFUSALS:
            rows.append(
                _RollupRow(
                    platform=platform,
                    benchmark=benchmark,
                    scale=scale,
                    result_path=str(bundle_path),
                    validator_status="refused-by-cli",
                    error_count=0,
                    warning_count=0,
                    first_error=_refusal_text(refusal),
                )
            )
            continue

        results = _validate_publishable_form(bundle_path, release_gate_runtime_envelopes=release_gate_runtime_envelopes)
        if not results:
            rows.append(
                _RollupRow(
                    platform=platform,
                    benchmark=benchmark,
                    scale=scale,
                    result_path=str(bundle_path),
                    validator_status="error",
                    error_count=1,
                    warning_count=0,
                    first_error="validate_bundles returned no result (manifest sidecar?)",
                )
            )
            continue

        result = results[0]
        errors = list(result.errors)
        warnings = result.warnings
        advisory = []
        unexpected = warnings
        if benchmark == "clickbench" and scale == "0.01":
            for index, warning in enumerate(warnings):
                if warning.startswith("nonstandard-scale: "):
                    advisory = [warning]
                    unexpected = warnings[:index] + warnings[index + 1 :]
                    break
        if refusal in _SCHEMA_VIOLATION_REFUSALS:
            errors.insert(0, _refusal_text(refusal))
        rows.append(
            _RollupRow(
                platform=platform,
                benchmark=benchmark,
                scale=scale,
                result_path=str(bundle_path),
                validator_status=_classify(bool(errors), bool(unexpected), bool(warnings)),
                error_count=len(errors),
                warning_count=len(warnings),
                first_error="; ".join(_bounded_text(text, 4096) for text in (*errors[:1], *advisory, *unexpected[:1])),
            )
        )
    return rows


_GATE_PASS_STATUSES = frozenset({"clean", "advisory_only"})


_UNOFFICIAL_REFUSALS = frozenset({corpus_rule.HELD_GATEWAY_ROUTED, corpus_rule.CLASS_SUBSCALE})
_SCHEMA_VIOLATION_REFUSALS = frozenset({corpus_rule.CLASS_UNDETERMINED, corpus_rule.HELD_NO_TIMED_PHASE})


def _refusal_text(refusal: str) -> str:
    return f"compliance_class={PUBLIC_REFUSAL_REASONS[refusal]}"


_TUNING_PRIVACY_PREFIX = "Public privacy contract rejects unanonymized tuning diagnostics"


def _validate_publishable_form(
    bundle_path: Path, *, release_gate_runtime_envelopes: bool = False
) -> list[ValidationResult]:
    raw = validate_bundles([bundle_path], release_gate_runtime_envelopes=release_gate_runtime_envelopes)
    if not any(error.startswith(_TUNING_PRIVACY_PREFIX) for result in raw for error in result.errors):
        return raw
    redacted, scratch = _redacted_publish_source(bundle_path)
    if redacted is None:
        return raw
    try:
        publishable = validate_bundles([redacted], release_gate_runtime_envelopes=release_gate_runtime_envelopes)
    finally:
        if scratch is not None:
            scratch.cleanup()
    if publishable:
        for error in raw[0].errors:
            if not error.startswith(_TUNING_PRIVACY_PREFIX) and error not in publishable[0].errors:
                publishable[0].error(error)
    return publishable


def _read_bundle_metadata(bundle_path: Path) -> tuple[str, str, str, str | None]:
    try:
        data = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "-", "-", "-", None
    if not isinstance(data, dict):
        return "-", "-", "-", None

    platform = "-"
    raw_platform = data.get("platform")
    if isinstance(raw_platform, dict):
        name = raw_platform.get("name")
        if isinstance(name, str) and name:
            platform = name

    benchmark = "-"
    scale = "-"
    refusal: str | None = None
    raw_benchmark = data.get("benchmark")
    if isinstance(raw_benchmark, dict):
        benchmark = corpus_rule.normalize_benchmark_id(raw_benchmark.get("id")) or "-"
        scale_factor = raw_benchmark.get("scale_factor")
        if scale_factor is not None:
            scale = str(scale_factor)
        refusal = corpus_rule.public_refusal_for_facts(corpus_rule.facts_from_result(data))

    return platform, benchmark, scale, refusal


def _classify(has_errors: bool, has_unexpected_warnings: bool, has_warnings: bool) -> str:
    if has_errors:
        return "error"
    if has_unexpected_warnings:
        return "warning_only"
    return "advisory_only" if has_warnings else "clean"


def _result_from_rows(rollup_tsv: Path, rows: Sequence[_RollupRow], *, floor: float) -> ValidateResult:
    clean = sum(1 for row in rows if row.validator_status == "clean")
    warning = sum(1 for row in rows if row.validator_status == "warning_only")
    error = sum(1 for row in rows if row.validator_status == "error")
    refused = sum(1 for row in rows if row.validator_status == "refused-by-cli")
    total = len(rows)
    denominator = total - refused
    acceptable = _gate_passes(rows)
    clean_rate = acceptable / denominator if denominator > 0 else 0.0
    return ValidateResult(
        phase="validate",
        rollup_tsv_path=rollup_tsv,
        clean_count=clean,
        advisory_count=sum(row.validator_status == "advisory_only" for row in rows),
        warning_count=warning,
        error_count=error,
        refused_count=refused,
        total=total,
        clean_rate=clean_rate,
        floor=floor,
        floor_breached=clean_rate < floor,
    )


def _render_tsv(rows: Sequence[_RollupRow]) -> str:
    body = [TSV_HEADER]
    body.extend(row.to_tsv() for row in rows)
    body.extend(_format_footer(rows))
    return "\n".join(body) + "\n"


def _format_footer(rows: Sequence[_RollupRow]) -> list[str]:
    total = len(rows)
    clean = sum(1 for row in rows if row.validator_status == "clean")
    error = sum(1 for row in rows if row.validator_status == "error")
    warning_only = sum(1 for row in rows if row.validator_status == "warning_only")
    refused = sum(1 for row in rows if row.validator_status == "refused-by-cli")
    submittable = total - refused
    lines = [
        f"# overall: total={total} submittable={submittable} clean={clean} "
        f"warning_only={warning_only} error={error} refused-by-cli={refused} "
        f"advisory_only={sum(row.validator_status == 'advisory_only' for row in rows)} "
        f"validator_clean_rate={_rate(_gate_passes(rows), submittable)}"
    ]

    by_platform: dict[str, list[_RollupRow]] = {}
    by_benchmark: dict[str, list[_RollupRow]] = {}
    for row in rows:
        by_platform.setdefault(row.platform, []).append(row)
        by_benchmark.setdefault(row.benchmark, []).append(row)

    for platform in sorted(by_platform):
        platform_rows = by_platform[platform]
        submittable_rows = [row for row in platform_rows if row.validator_status != "refused-by-cli"]
        platform_clean = sum(1 for row in submittable_rows if row.validator_status == "clean")
        lines.append(
            f"# platform={_tsv_text(platform)}: total={len(platform_rows)} submittable={len(submittable_rows)} "
            f"clean={platform_clean} advisory_only={sum(row.validator_status == 'advisory_only' for row in platform_rows)} "
            f"validator_clean_rate={_rate(_gate_passes(submittable_rows), len(submittable_rows))}"
        )

    for benchmark in sorted(by_benchmark):
        benchmark_rows = by_benchmark[benchmark]
        submittable_rows = [row for row in benchmark_rows if row.validator_status != "refused-by-cli"]
        benchmark_clean = sum(1 for row in submittable_rows if row.validator_status == "clean")
        lines.append(
            f"# benchmark={_tsv_text(benchmark)}: total={len(benchmark_rows)} submittable={len(submittable_rows)} "
            f"clean={benchmark_clean} advisory_only={sum(row.validator_status == 'advisory_only' for row in benchmark_rows)} "
            f"validator_clean_rate={_rate(_gate_passes(submittable_rows), len(submittable_rows))}"
        )

    return lines


def _gate_passes(rows: Sequence[_RollupRow]) -> int:
    return sum(row.validator_status in _GATE_PASS_STATUSES for row in rows)


def _rate(numerator: int, denominator: int) -> str:
    if denominator == 0:
        return "n/a"
    return f"{(100 * numerator / denominator):.1f}%"


def _aborted_validate_result(
    rollup_tsv: Path,
    *,
    floor: float,
    reason: str,
) -> ValidateResult:
    return ValidateResult(
        phase="validate",
        aborted=True,
        abort_reason=reason,
        rollup_tsv_path=rollup_tsv,
        clean_count=0,
        advisory_count=0,
        warning_count=0,
        error_count=0,
        refused_count=0,
        total=0,
        clean_rate=0.0,
        floor=floor,
        floor_breached=False,
    )


def parse_validator_status_by_path(rollup_tsv: Path) -> dict[Path, str]:
    out: dict[Path, str] = {}
    with rollup_tsv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader, [])
        try:
            status_idx = header.index("validator_status")
            path_idx = header.index("result_path")
        except ValueError:
            return out
        for fields in reader:
            if len(fields) <= max(status_idx, path_idx):
                continue
            result_path = fields[path_idx]
            if not result_path:
                continue
            out[Path(result_path).resolve()] = fields[status_idx]
    return out
