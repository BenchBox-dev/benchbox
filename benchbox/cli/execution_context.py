from __future__ import annotations

from dataclasses import dataclass

from benchbox.cli.composite_params import CompressionConfig, ForceConfig, ValidationConfig
from benchbox.core.results.plans_companion import PLAN_CAPTURE_SCOPE_ALL
from benchbox.core.schemas import ExecutionContext
from benchbox.core.tuning import modes as tuning_modes


@dataclass(frozen=True)
class PlanCaptureSettings:
    capture_plans: bool
    strict: bool
    scope: str = PLAN_CAPTURE_SCOPE_ALL
    analyze: bool | None = None
    queries: list[str] | None = None


@dataclass(frozen=True)
class RunOptions:
    compression: CompressionConfig
    validation: ValidationConfig
    force: ForceConfig
    official: bool
    non_interactive: bool


def build_execution_context(
    phases_to_run: list[str],
    seed: int | None,
    mode: str | None,
    queries_to_run: list[str] | None,
    tuning: str | None,
    options: RunOptions,
    plan_capture: PlanCaptureSettings,
    billable_acknowledgement: dict[str, object] | None = None,
) -> ExecutionContext:
    compression, validation, force = options.compression, options.validation, options.force
    scoped = plan_capture.capture_plans and plan_capture.scope != PLAN_CAPTURE_SCOPE_ALL
    return ExecutionContext(
        entry_point="cli",
        phases=phases_to_run,
        seed=seed,
        compression_enabled=compression.enabled,
        compression_type=compression.type,
        compression_level=compression.level,
        mode=mode or "sql",
        official=options.official,
        validation_mode=validation.mode if validation.mode != "exact" else None,
        force_datagen=force.datagen,
        force_upload=force.upload,
        query_subset=queries_to_run,
        capture_plans=plan_capture.capture_plans,
        strict_plan_capture=plan_capture.strict,
        plan_capture_scope=plan_capture.scope if scoped else None,
        plan_queries=plan_capture.queries,
        analyze_plans=plan_capture.analyze,
        non_interactive=options.non_interactive,
        tuning_mode=tuning_modes.NOTUNING if tuning == tuning_modes.NOTUNING else tuning,
        billable_platform_acknowledgement=billable_acknowledgement,
    )
