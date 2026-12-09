from __future__ import annotations

from benchbox.cli.composite_params import CompressionConfig, ForceConfig, ValidationConfig
from benchbox.core.results.plans_companion import PLAN_CAPTURE_SCOPE_ALL
from benchbox.core.schemas import ExecutionContext
from benchbox.core.tuning import modes as tuning_modes


def build_execution_context(
    phases_to_run: list[str],
    seed: int | None,
    compression: CompressionConfig,
    mode: str | None,
    official: bool,
    validation: ValidationConfig,
    force: ForceConfig,
    queries_to_run: list[str] | None,
    capture_plans: bool,
    strict_plan_capture: bool,
    non_interactive: bool,
    tuning: str | None,
    plan_capture_scope: str = PLAN_CAPTURE_SCOPE_ALL,
    billable_acknowledgement: dict[str, object] | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        entry_point="cli",
        phases=phases_to_run,
        seed=seed,
        compression_enabled=compression.enabled,
        compression_type=compression.type,
        compression_level=compression.level,
        mode=mode or "sql",
        official=official,
        validation_mode=validation.mode if validation.mode != "exact" else None,
        force_datagen=force.datagen,
        force_upload=force.upload,
        query_subset=queries_to_run,
        capture_plans=capture_plans,
        strict_plan_capture=strict_plan_capture,
        plan_capture_scope=plan_capture_scope
        if capture_plans and plan_capture_scope != PLAN_CAPTURE_SCOPE_ALL
        else None,
        non_interactive=non_interactive,
        tuning_mode=tuning_modes.NOTUNING if tuning == tuning_modes.NOTUNING else tuning,
        billable_platform_acknowledgement=billable_acknowledgement,
    )
