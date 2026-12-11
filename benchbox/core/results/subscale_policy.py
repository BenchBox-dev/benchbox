from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

OFFICIAL_COMPLIANCE_CLASS = "official"

_rule_path = Path(__file__).with_name("corpus_rule.py")
_rule_spec = importlib.util.spec_from_file_location("_benchbox_subscale_corpus_rule", _rule_path)
if _rule_spec is None or _rule_spec.loader is None:
    raise ImportError(f"Cannot load corpus rule from {_rule_path}")
_corpus_rule = importlib.util.module_from_spec(_rule_spec)
sys.modules[_rule_spec.name] = _corpus_rule
_rule_spec.loader.exec_module(_corpus_rule)
SUBSCALE_COMPLIANCE_CLASS = "unofficial_subscale"
NONSTANDARD_COMPLIANCE_CLASS = "unofficial_nonstandard"
UNOFFICIAL_COMPLIANCE_CLASSES = frozenset({SUBSCALE_COMPLIANCE_CLASS, NONSTANDARD_COMPLIANCE_CLASS})
RANKING_EXCLUDED_COMPLIANCE_CLASSES = frozenset({NONSTANDARD_COMPLIANCE_CLASS})
SUBSCALE_UPPER_BOUNDS = {"tpch": 1.0, "tpcds": 1.0}


def normalize_tpc_benchmark_id(benchmark_id: Any) -> str:
    return "".join(character for character in str(benchmark_id or "").lower() if character.isalnum())


def _scale_table(benchmark_id: Any, scale: float) -> tuple[bool | None, bool]:
    try:
        return _corpus_rule.is_standard_scale(benchmark_id, scale), _corpus_rule.is_test_scale(benchmark_id, scale)
    except RuntimeError as error:
        try:
            from benchbox.core.benchmark_registry import get_scale_factor_rule
        except ImportError:
            raise error from None
        try:
            rule = get_scale_factor_rule(str(benchmark_id))
        except ValueError:
            return None, False
        benchmark = _corpus_rule.normalize_benchmark_id(benchmark_id)
        scales = {"scales": {benchmark: {"standard": rule.standard, "test": rule.test}}}
        return (
            _corpus_rule.is_standard_scale(benchmark, scale, scales),
            _corpus_rule.is_test_scale(benchmark, scale, scales),
        )


def is_subscale_tpc(benchmark_id: Any, scale_factor: Any) -> bool:
    try:
        scale = float(scale_factor)
    except (TypeError, ValueError):
        return False
    benchmark = normalize_tpc_benchmark_id(benchmark_id)
    bound = SUBSCALE_UPPER_BOUNDS.get(benchmark)
    if bound is not None:
        return 0 < scale < bound
    return benchmark == "tpcdi" and _scale_table(benchmark, scale)[1]


def is_nonstandard_scale(benchmark_id: Any, scale_factor: Any) -> bool:
    if isinstance(scale_factor, bool) or scale_factor is None:
        return False
    try:
        scale = float(scale_factor)
    except (TypeError, ValueError):
        return False
    standard, test = _scale_table(benchmark_id, scale)
    return standard is False and not test


def effective_compliance_class(benchmark_id: Any, scale_factor: Any, recorded: Any) -> str | None:
    if is_nonstandard_scale(benchmark_id, scale_factor):
        return NONSTANDARD_COMPLIANCE_CLASS
    if is_subscale_tpc(benchmark_id, scale_factor):
        return SUBSCALE_COMPLIANCE_CLASS
    if recorded is not None:
        return str(getattr(recorded, "value", recorded))
    return None


def gateway_routed(gateway: Any) -> bool:
    return isinstance(gateway, Mapping) and bool(gateway.get("routed"))


unverified_native_query_generator_used = _corpus_rule.unverified_native_query_generator_used


def execution_metadata_query_generator(execution_metadata: Any) -> Any:
    if not isinstance(execution_metadata, Mapping):
        return None
    run_config = execution_metadata.get("run_config")
    return run_config.get("query_generator") if isinstance(run_config, Mapping) else None


def routed_compliance_class(compliance_class: Any, gateway: Any, *, query_generator: Any = None) -> str | None:
    if gateway_routed(gateway) or unverified_native_query_generator_used(query_generator):
        return NONSTANDARD_COMPLIANCE_CLASS
    if compliance_class is None:
        return None
    return str(getattr(compliance_class, "value", compliance_class))


def platform_info_gateway(platform_info: Any) -> Any:
    if not isinstance(platform_info, Mapping):
        return None
    if "gateway" in platform_info:
        return platform_info["gateway"]
    configuration = platform_info.get("configuration")
    return configuration.get("gateway") if isinstance(configuration, Mapping) else None


def result_gateway_routed(result: Any) -> bool:
    return gateway_routed(platform_info_gateway(getattr(result, "platform_info", None)))


def result_query_generator(result: Any) -> Any:
    return execution_metadata_query_generator(getattr(result, "execution_metadata", None))


def result_compliance_class(result: Any) -> str | None:
    gateway = platform_info_gateway(getattr(result, "platform_info", None))
    query_generator = execution_metadata_query_generator(getattr(result, "execution_metadata", None))
    return routed_compliance_class(getattr(result, "compliance_class", None), gateway, query_generator=query_generator)


def unofficial_metric_marker(compliance_class: str) -> dict[str, Any]:
    return {"unofficial": True, "reason": f"compliance_class={compliance_class}"}
