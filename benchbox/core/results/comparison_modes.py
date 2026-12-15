from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from benchbox.core.results.fetch_mode import (
    LEGACY_FETCH_MODE,
    MIXED_FETCH_MODE,
    SUMMARY_FETCH_MODES,
    summarize_fetch_modes,
)
from benchbox.core.results.maintenance_method import LEGACY_MAINTENANCE_METHOD
from benchbox.core.results.power_stream_policy import bundle_power_sequence, results_power_sequence
from benchbox.core.results.timer_scope import TIMING_METHOD_LEGACY


class ModeField(NamedTuple):
    name: str
    read: Callable[[Mapping[str, Any]], str | None]
    read_results: Callable[[Any], str | None]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def query_fetch_mode(query: Any) -> Any:
    if isinstance(query, Mapping):
        return query.get("fetch_mode")
    return getattr(query, "fetch_mode", None)


def _query_status(query: Any) -> Any:
    if isinstance(query, Mapping):
        return query.get("status")
    return getattr(query, "status", None)


def queries_fetch_mode(queries: Iterable[Any]) -> str:
    successful = [query_fetch_mode(query) for query in queries if _query_status(query) == "SUCCESS"]
    return summarize_fetch_modes(successful) or LEGACY_FETCH_MODE


def bundle_fetch_mode(bundle: Mapping[str, Any]) -> str:
    recorded = _mapping(bundle.get("run")).get("fetch_mode")
    if isinstance(recorded, str) and recorded in SUMMARY_FETCH_MODES:
        return recorded
    queries = bundle.get("queries")
    return queries_fetch_mode(queries if isinstance(queries, Sequence) else ())


def results_fetch_mode(results: Any) -> str:
    return queries_fetch_mode(getattr(results, "query_results", None) or ())


def stored_fetch_mode(metadata: Mapping[str, Any]) -> str:
    recorded = metadata.get("fetch_mode")
    return recorded if isinstance(recorded, str) and recorded in SUMMARY_FETCH_MODES else LEGACY_FETCH_MODE


def bundle_maintenance_method(bundle: Mapping[str, Any]) -> str | None:
    recorded = _mapping(bundle.get("run")).get("maintenance_method")
    if isinstance(recorded, str) and recorded:
        return recorded
    phase = _mapping(_mapping(bundle.get("phases")).get("maintenance_test"))
    if phase and phase.get("status") != "NOT_RUN":
        return str(phase.get("maintenance_method") or LEGACY_MAINTENANCE_METHOD)
    return None


def results_maintenance_method(results: Any) -> str | None:
    phase = getattr(getattr(results, "execution_phases", None), "maintenance_test", None)
    if phase is None:
        return None
    return phase.maintenance_method or LEGACY_MAINTENANCE_METHOD


def _timing_method_label(value: Any) -> str:
    if type(value) is int and value >= TIMING_METHOD_LEGACY:
        return str(value)
    return str(TIMING_METHOD_LEGACY)


def bundle_timing_method(bundle: Mapping[str, Any]) -> str:
    return _timing_method_label(_mapping(bundle.get("run")).get("timing_method"))


def results_timing_method(results: Any) -> str:
    return _timing_method_label(getattr(results, "timing_method", None))


def stored_timing_method(metadata: Mapping[str, Any]) -> int:
    return int(_timing_method_label(metadata.get("timing_method")))


CONFIG_CAPTURE_CURRENT = "current"
CONFIG_CAPTURE_MCP_BEFORE_PARITY = "mcp-before-config-parity"
CONFIG_CAPTURE_VERSION = 1


def bundle_config_capture(bundle: Mapping[str, Any]) -> str:
    execution = _mapping(bundle.get("execution"))
    if execution.get("entry_point") != "mcp":
        return CONFIG_CAPTURE_CURRENT
    recorded = execution.get("config_capture")
    if type(recorded) is int and recorded >= CONFIG_CAPTURE_VERSION:
        return CONFIG_CAPTURE_CURRENT
    config = _mapping(bundle.get("config"))
    if config.get("compression") or config.get("platform_options"):
        return CONFIG_CAPTURE_CURRENT
    return CONFIG_CAPTURE_MCP_BEFORE_PARITY


def results_config_capture(results: Any) -> str:
    return CONFIG_CAPTURE_CURRENT


def _bundle_obt_workload(bundle: Mapping[str, Any]) -> str | None:
    if _mapping(bundle.get("benchmark")).get("id") != "tpcds_obt":
        return None
    from benchbox.core.results.query_workload_policy import bundle_query_workload_tag

    return bundle_query_workload_tag(bundle) or "unseeded historical workload"


def _results_obt_workload(result: Any) -> str | None:
    if getattr(result, "benchmark_id", None) != "tpcds_obt":
        return None
    metadata = _mapping(getattr(result, "execution_metadata", None))
    if "obt_workload" in metadata:
        return metadata["obt_workload"]
    from benchbox.core.results.schema import build_result_payload

    return _bundle_obt_workload(build_result_payload(result))


RUN_MODE_FIELDS: tuple[ModeField, ...] = (
    ModeField("fetch mode", bundle_fetch_mode, results_fetch_mode),
    ModeField("timing method", bundle_timing_method, results_timing_method),
    ModeField("maintenance method", bundle_maintenance_method, results_maintenance_method),
    ModeField("run configuration capture", bundle_config_capture, results_config_capture),
    ModeField("power sequence", bundle_power_sequence, results_power_sequence),
    ModeField("TPC-DS OBT workload", _bundle_obt_workload, _results_obt_workload),
)


class IncomparableModesError(ValueError):
    def __init__(self, differences: Sequence[str]) -> None:
        self.differences = list(differences)
        super().__init__(
            "Runs were measured under different modes: "
            + "; ".join(self.differences)
            + ". Results are compared and ranked within one mode only."
        )


def _difference(name: str, values: Sequence[str | None]) -> str | None:
    recorded = [value for value in values if value is not None]
    if len(set(recorded)) <= 1 and MIXED_FETCH_MODE not in recorded:
        return None
    if MIXED_FETCH_MODE in recorded:
        return f"{name} is mixed within a run ({', '.join(recorded)})"
    return f"{name} differs ({' vs '.join(recorded)})"


def bundle_mode_differences(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    differences = (_difference(field.name, (field.read(baseline), field.read(current))) for field in RUN_MODE_FIELDS)
    return [difference for difference in differences if difference is not None]


def modes_comparable(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    return not bundle_mode_differences(baseline, current)


def require_comparable_modes(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> None:
    differences = bundle_mode_differences(baseline, current)
    if differences:
        raise IncomparableModesError(differences)


def results_mode_differences(results: Sequence[Any]) -> list[str]:
    differences = (
        _difference(field.name, [field.read_results(result) for result in results]) for field in RUN_MODE_FIELDS
    )
    return [difference for difference in differences if difference is not None]
