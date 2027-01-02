from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from benchbox.core.execution_variant import (
    EXACT_MONEY,
    FLOAT_MONEY,
    MONEY_TYPE_KEY,
    NATIVE_EXECUTION_CLASS,
    NATIVE_TABLE_MODE,
    NO_GATEWAY,
    NO_MONEY,
    UNKNOWN_MONEY,
    append_variant_suffix,
    manifest_default_deployment,
    resolve_variant_platform_id,
    table_mode_label,
    table_mode_tag,
)
from benchbox.core.platform_manifest import (
    DEFAULT_EXECUTION_ENGINE,
    get_all_platform_aliases,
    get_platform_manifest_entry,
)
from benchbox.core.results.corpus_rule import normalize_benchmark_id
from benchbox.core.results.query_workload_policy import (
    READ_PRIMITIVES_UNIT_PRICE_QUERY_ID,
    READ_PRIMITIVES_UNIT_PRICE_REVISION_PLAIN,
    effective_query_revisions,
)
from benchbox.core.results.release_history import resolve_benchbox_version
from benchbox.utils.environment import EXECUTION_CLASSES

UNKNOWN = "unknown"
LEGACY_STREAMING_ENGINE = "streaming"
_POLARS_DATAFRAME_PLATFORM_ID = "polars-df"
_TRUE_STRINGS = frozenset({"true", "1", "yes", "on"})
_ATHENA_PLATFORM_NAME = "athena"
_NULLABLE_RECEIPT_KEYS = frozenset({"applied", "applied_class"})
MANIFEST_SUFFIX = ".manifest.json"
_MANIFEST_ENVIRONMENT_KEYS = ("execution_class", "container_runtime", "container_host_os", "execution_class_evidence")
FLOAT_ERA_MONEY_BENCHMARKS = frozenset(
    {
        "ai_primitives",
        "amplab",
        "coffeeshop",
        "datavault",
        "h2odb",
        "metadata_primitives",
        "nyctaxi",
        "read_primitives",
        "tpcdi",
        "tpcds",
        "tpcds_obt",
        "tpch",
        "tpch_skew",
        "tpchavoc",
        "transaction_primitives",
        "write_primitives",
    }
)
MONEY_BENCHMARKS = FLOAT_ERA_MONEY_BENCHMARKS | {"ssb"}
_TPCDS_FLOAT_EXCEPTIONS = ("Q4", "Q23", "Q66")
_FLOAT_EXCEPTIONS = {
    "tpcds": _TPCDS_FLOAT_EXCEPTIONS,
    "tpcds_obt": _TPCDS_FLOAT_EXCEPTIONS,
    "write_primitives": ("KLL and REQ price quantile sketches",),
    "nyctaxi": ("passenger-count-analysis", "cross-fare-comparison", "tip-analysis", "revenue-by-payment-type"),
    "read_primitives": (
        "statistical_variance_stddev",
        "statistical_correlation",
        "timeseries_trend_analysis",
        "statistical_percentiles",
    ),
    "h2odb": ("Q9",),
}
_TPCH_CLICKHOUSE_EXCEPTIONS = ("Q11", "Q14")
_CLICKHOUSE_FLOAT_EXCEPTIONS = {
    "tpch": _TPCH_CLICKHOUSE_EXCEPTIONS,
    "tpch_skew": _TPCH_CLICKHOUSE_EXCEPTIONS,
    "datavault": _TPCH_CLICKHOUSE_EXCEPTIONS,
    "tpchavoc": tuple(
        f"{query}_v{variant}"
        for query, variants in ((11, (1, 2, 3, 5, 6, 7, 8, 9, 10)), (14, (1, 2, 3, 4, 5, 6, 7, 9, 10)))
        for variant in variants
    ),
    "tpcds": ("Q58",),
    "tpcds_obt": ("Q58",),
    "read_primitives": ("list_transform",),
}
FIRST_MONEY_RECORD_RELEASE = Version("0.6.1")
_FLOAT_MONEY_SQL_PLATFORMS = frozenset({"sqlite", "questdb"})
_INFERRED_EXTERNAL_TEXT_PLATFORMS = frozenset({"duckdb", "motherduck", "hardcharger"})
_FLOAT_DIVISION_SQL_PLATFORMS = frozenset(
    {"duckdb", "ducklake", "motherduck", "gizmosql", "hardcharger", "pg-duckdb", "pg-mooncake", "datafusion"}
)
_FIRST_DATAFUSION_DECIMAL_LOAD_RELEASE = Version("0.5.0rc1")
_FLOAT_BULK_LOAD_BENCHMARKS = frozenset({"transaction_primitives", "write_primitives"})
_DATAFRAME_ONLY_PLATFORMS = frozenset({"polars", "pandas", "dask", "cudf"})


class ExecutionClassError(Exception):
    pass


DATAFRAME_DISPLAY_SUFFIX = " (DataFrame)"


def strip_dataframe_display_suffix(platform: Any) -> str:
    return str(platform).replace(DATAFRAME_DISPLAY_SUFFIX, "")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _record(value: Any) -> dict[str, Any]:
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    return dict(value) if isinstance(value, Mapping) else {}


def execution_engine_payload(receipt: Any) -> dict[str, Any]:
    record = _record(receipt)
    if not record.get("requested"):
        return {}
    payload = {
        key: value
        for key, value in record.items()
        if key in _NULLABLE_RECEIPT_KEYS or (value is not None and value != {})
    }
    if isinstance(payload.get("applied_native"), Mapping):
        payload["applied_native"] = dict(payload["applied_native"])
    return payload


def gateway_payload(gateway: Any) -> dict[str, Any]:
    record = _record(gateway)
    if not record.get("name") or record.get("routed") is not True:
        return {}
    return {"name": record["name"], "routed": True}


def _is_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() in _TRUE_STRINGS


MODE_VARIANT_SUFFIXES = {"dataframe": "df", "sql": "sql"}


def _legacy_streaming_requested(bundle: Mapping[str, Any]) -> bool:
    if _variant_platform_id(bundle) != _POLARS_DATAFRAME_PLATFORM_ID:
        return False
    platform_options = _mapping(_mapping(bundle.get("config")).get("platform_options"))
    return _is_true(platform_options.get("streaming"))


def read_execution_engine(bundle: Mapping[str, Any]) -> dict[str, Any]:
    platform = _mapping(bundle.get("platform"))
    recorded = execution_engine_payload(platform.get("execution_engine"))
    if recorded:
        return recorded

    reading: dict[str, Any] = {"requested": DEFAULT_EXECUTION_ENGINE, "applied": UNKNOWN, "observed": UNKNOWN}
    platform_config = _mapping(platform.get("config"))
    engine_requested = platform_config.get("engine_requested")
    if isinstance(engine_requested, str) and engine_requested and engine_requested != DEFAULT_EXECUTION_ENGINE:
        reading.update(requested=engine_requested, resolution="explicit")
    elif engine_requested == DEFAULT_EXECUTION_ENGINE:
        reading["resolution"] = "version_default"
    elif _legacy_streaming_requested(bundle):
        reading.update(requested=LEGACY_STREAMING_ENGINE, resolution="legacy_option")
    else:
        requested = _mapping(bundle.get("config")).get("execution_engine")
        if isinstance(requested, str) and requested:
            reading.update(requested=requested)
    return reading


def read_requested_variant(bundle: Mapping[str, Any]) -> tuple[str | None, str, str | None]:
    platform = _mapping(bundle.get("platform"))
    selected = _mapping(platform.get("deployment")).get("selected")
    gateway = gateway_payload(platform.get("gateway")).get("name")
    requested = read_execution_engine(bundle).get("requested") or DEFAULT_EXECUTION_ENGINE
    return (str(selected) if selected else None, str(requested), str(gateway) if gateway else None)


def _variant_platform_id(bundle: Mapping[str, Any]) -> str | None:
    name = _mapping(bundle.get("platform")).get("name")
    config = _mapping(bundle.get("config"))
    return resolve_variant_platform_id(
        (str(name) if name else None,), config.get("execution_mode") or config.get("mode")
    )


def _declared_class(block: Mapping[str, Any], origin: str) -> str | None:
    value = block.get("execution_class")
    if value is None:
        return None
    if value not in EXECUTION_CLASSES:
        raise ExecutionClassError(f"{origin} execution_class {value!r} must be one of {list(EXECUTION_CLASSES)}")
    return str(value)


def read_recorded_execution_class(bundle: Mapping[str, Any]) -> str | None:
    environment = _mapping(bundle.get("environment"))
    declared = {
        value
        for value in (
            _declared_class(environment, "environment"),
            _declared_class(_mapping(environment.get("client_host")), "environment.client_host"),
        )
        if value
    }
    if len(declared) > 1:
        raise ExecutionClassError(f"environment records conflicting execution classes {sorted(declared)}")
    return next(iter(declared), None)


def read_manifest_execution_environment(bundle_path: Path | None) -> dict[str, str]:
    if bundle_path is None:
        return {}
    try:
        payload = json.loads(bundle_path.with_name(f"{bundle_path.stem}{MANIFEST_SUFFIX}").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, Mapping):
        return {}
    _declared_class(payload, "manifest")
    return {
        key: payload[key] for key in _MANIFEST_ENVIRONMENT_KEYS if isinstance(payload.get(key), str) and payload[key]
    }


def read_execution_environment(bundle: Mapping[str, Any], bundle_path: Path | None = None) -> dict[str, str]:
    environment = _mapping(bundle.get("environment"))
    host = _mapping(environment.get("client_host"))
    attested = read_manifest_execution_environment(bundle_path)
    recorded = read_recorded_execution_class(bundle)
    attested_class = attested.get("execution_class")
    inferred = (host.get("execution_class_source") or environment.get("execution_class_source")) == "inferred"
    overridden = bool(inferred and attested_class)
    if recorded and attested_class and recorded != attested_class and not overridden:
        raise ExecutionClassError(
            f"bundle records execution_class {recorded!r} but its manifest sidecar attests {attested_class!r}"
        )
    sources = (attested, host, environment) if overridden else (host, environment, attested)
    reading = {
        key: str(value)
        for key in ("container_runtime", "container_host_os")
        if (value := next((source[key] for source in sources if source.get(key)), None))
    }
    reading["execution_class"] = attested_class if overridden else recorded or attested_class or NATIVE_EXECUTION_CLASS
    return reading


def read_execution_class(bundle: Mapping[str, Any], bundle_path: Path | None = None) -> str:
    return read_execution_environment(bundle, bundle_path)["execution_class"]


def non_default_execution_mode(bundle: Mapping[str, Any]) -> str | None:
    config = _mapping(bundle.get("config"))
    mode = config.get("execution_mode") or config.get("mode")
    platform = _variant_platform_id(bundle)
    entry = get_platform_manifest_entry(get_all_platform_aliases().get(platform, platform)) if platform else None
    default = entry.capabilities.get("default_mode") if entry else None
    return mode if mode in MODE_VARIANT_SUFFIXES and default and mode != default else None


def read_table_mode(bundle: Mapping[str, Any]) -> tuple[str, str | None]:
    config = _mapping(bundle.get("config"))
    table_mode = str(config.get("table_mode") or NATIVE_TABLE_MODE).strip().lower()
    external_format = config.get("external_format")
    if table_mode == NATIVE_TABLE_MODE or not external_format:
        return table_mode, None
    return table_mode, str(external_format).strip().lower()


def _producer_version(bundle: Mapping[str, Any]) -> Version | None:
    version = _mapping(bundle.get("export")).get("benchbox_version")
    if not isinstance(version, str):
        return None
    try:
        return Version(version)
    except InvalidVersion:
        return None


def _records_money_type(bundle: Mapping[str, Any]) -> bool:
    version = _producer_version(bundle)
    return version is not None and version >= FIRST_MONEY_RECORD_RELEASE


def _datafusion_loaded_decimals_as_float(bundle: Mapping[str, Any]) -> bool:
    version = _producer_version(bundle)
    if version is None:
        inferred, _ = resolve_benchbox_version(None, _mapping(bundle.get("run")).get("timestamp"))
        version = Version(inferred) if inferred else None
    return version is None or version < _FIRST_DATAFUSION_DECIMAL_LOAD_RELEASE


def _bundle_benchmark(bundle: Mapping[str, Any]) -> str | None:
    block = _mapping(bundle.get("benchmark"))
    return normalize_benchmark_id(block.get("id") or block.get("name"))


def read_money_type(bundle: Mapping[str, Any]) -> str | None:
    config = _mapping(bundle.get("config"))
    recorded = config.get(MONEY_TYPE_KEY)
    if isinstance(recorded, str) and recorded:
        return recorded
    if _records_money_type(bundle):
        return None
    benchmark = _bundle_benchmark(bundle)
    if benchmark not in FLOAT_ERA_MONEY_BENCHMARKS:
        return None
    platform = _variant_platform_id(bundle) or ""
    dataframe = (
        (config.get("execution_mode") or config.get("mode")) == "dataframe"
        or platform.endswith("-df")
        or platform in _DATAFRAME_ONLY_PLATFORMS
    )
    if benchmark in ("datavault", "nyctaxi") or dataframe or platform in _FLOAT_MONEY_SQL_PLATFORMS:
        return FLOAT_MONEY
    if platform == "datafusion" and _datafusion_loaded_decimals_as_float(bundle):
        return FLOAT_MONEY
    table_mode, external_format = read_table_mode(bundle)
    if platform in _INFERRED_EXTERNAL_TEXT_PLATFORMS and table_mode == "external" and external_format in ("csv", "tbl"):
        return FLOAT_MONEY
    return UNKNOWN_MONEY if benchmark in _FLOAT_BULK_LOAD_BENCHMARKS else None


def recorded_money_state(recorded: Any, benchmark_id: str | None) -> str:
    if recorded in (FLOAT_MONEY, UNKNOWN_MONEY, NO_MONEY):
        return recorded
    if recorded in (EXACT_MONEY, "decimal", "integer"):
        return EXACT_MONEY
    if recorded:
        return UNKNOWN_MONEY
    return UNKNOWN_MONEY if normalize_benchmark_id(benchmark_id) in MONEY_BENCHMARKS else NO_MONEY


def money_state(bundle: Mapping[str, Any]) -> str:
    recorded = read_money_type(bundle)
    benchmark = _bundle_benchmark(bundle)
    if recorded is None and not _records_money_type(bundle):
        return EXACT_MONEY if benchmark in MONEY_BENCHMARKS else NO_MONEY
    return recorded_money_state(recorded, benchmark)


def money_ranking(state: str) -> str:
    return EXACT_MONEY if state == NO_MONEY else state


def money_cohort(state: str | None) -> str | None:
    return state if state in (FLOAT_MONEY, UNKNOWN_MONEY) else None


def money_arithmetic(bundle: Mapping[str, Any]) -> str:
    return money_ranking(money_state(bundle))


def _divides_decimals_as_float(bundle: Mapping[str, Any], platform: str) -> bool:
    if platform == "pg-duckdb" and read_execution_engine(bundle).get("applied") == "postgres":
        return False
    return platform in _FLOAT_DIVISION_SQL_PLATFORMS


def money_float_exceptions(bundle: Mapping[str, Any]) -> str | None:
    benchmark = _bundle_benchmark(bundle)
    if benchmark is None or money_state(bundle) != EXACT_MONEY:
        return None
    names = _FLOAT_EXCEPTIONS.get(benchmark, ())
    platform = _variant_platform_id(bundle) or ""
    if platform.startswith(("clickhouse", "chdb")):
        names += _CLICKHOUSE_FLOAT_EXCEPTIONS.get(benchmark, ())
    elif platform == "questdb" and benchmark == "read_primitives":
        names += ("list_transform",)
    elif benchmark == "read_primitives" and (
        _divides_decimals_as_float(bundle, platform)
        or effective_query_revisions(bundle)[0].get(READ_PRIMITIVES_UNIT_PRICE_QUERY_ID)
        == READ_PRIMITIVES_UNIT_PRICE_REVISION_PLAIN
    ):
        names += (READ_PRIMITIVES_UNIT_PRICE_QUERY_ID,)
    return ", ".join(names) or None


def published_variant_id(bundle: Mapping[str, Any], base: str, bundle_path: Path | None = None) -> str:
    mode = non_default_execution_mode(bundle)
    return append_variant_suffix(
        f"{base}-{MODE_VARIANT_SUFFIXES[mode]}" if mode else base,
        _variant_platform_id(bundle),
        *read_requested_variant(bundle),
        read_execution_class(bundle, bundle_path),
        table_mode_tag(*read_table_mode(bundle)),
        money_arithmetic(bundle),
    )


@dataclass(frozen=True)
class ExecutionVariant:
    deployment: str | None
    default_deployment: str | None
    execution_engine: str
    gateway: str
    execution_class: str = NATIVE_EXECUTION_CLASS
    table_mode: str = NATIVE_TABLE_MODE
    external_format: str | None = None
    money_arithmetic: str = EXACT_MONEY

    @property
    def deployment_choice(self) -> str | None:
        return None if self.deployment == self.default_deployment else self.deployment

    @property
    def table_tag(self) -> str | None:
        return table_mode_tag(self.table_mode, self.external_format)

    def comparison_key(self) -> tuple[str | None, str, str, str, str | None, str]:
        return (
            self.deployment_choice,
            self.execution_engine,
            self.gateway,
            self.execution_class,
            self.table_tag,
            self.money_arithmetic,
        )

    def describe(self) -> str:
        description = (
            f"deployment={self.deployment or 'default'}, "
            f"execution engine={self.execution_engine}, gateway={self.gateway}"
        )
        if self.execution_class != NATIVE_EXECUTION_CLASS:
            description += f", execution class={self.execution_class}"
        if self.table_tag:
            description += f", table mode={table_mode_label(self.table_tag)}"
        if self.money_arithmetic != EXACT_MONEY:
            description += f", money arithmetic={self.money_arithmetic}"
        return description


class IncomparableVariantsError(ValueError):
    def __init__(self, differences: Sequence[str]) -> None:
        self.differences = list(differences)
        super().__init__(
            "Runs use different execution variants: "
            + "; ".join(self.differences)
            + ". Compare runs of the same deployment, execution engine, gateway, execution class, table mode and money arithmetic."
        )


def read_execution_variant(bundle: Mapping[str, Any]) -> ExecutionVariant:
    deployment, engine, gateway = read_requested_variant(bundle)
    default = manifest_default_deployment(_variant_platform_id(bundle))
    return ExecutionVariant(
        deployment or default,
        default,
        engine,
        gateway or NO_GATEWAY,
        read_recorded_execution_class(bundle) or NATIVE_EXECUTION_CLASS,
        *read_table_mode(bundle),
        money_arithmetic(bundle),
    )


def platform_info_bundle(
    name: str | None,
    platform_info: Mapping[str, Any] | None,
    *,
    deployment: Any = None,
    execution_engine: Any = None,
    execution_environment: Any = None,
) -> dict[str, Any]:
    info = _mapping(platform_info)
    environment = _record(execution_environment)
    client_host = _record(environment.get("client_host"))
    return {
        "environment": {"client_host": client_host} if client_host else {},
        "platform": {
            "name": name,
            "deployment": _record(deployment) or _record(info.get("deployment")),
            "execution_engine": _record(execution_engine) or _record(info.get("execution_engine")),
            "gateway": _record(info.get("gateway")),
            "config": dict(info),
        },
    }


def variant_differences(baseline: ExecutionVariant, current: ExecutionVariant) -> list[str]:
    parts = (
        (
            "deployment",
            baseline.deployment_choice != current.deployment_choice,
            baseline.deployment or "default",
            current.deployment or "default",
        ),
        (
            "execution engine",
            baseline.execution_engine != current.execution_engine,
            baseline.execution_engine,
            current.execution_engine,
        ),
        ("gateway", baseline.gateway != current.gateway, baseline.gateway, current.gateway),
        (
            "execution class",
            baseline.execution_class != current.execution_class,
            baseline.execution_class,
            current.execution_class,
        ),
        (
            "table mode",
            baseline.table_tag != current.table_tag,
            table_mode_label(baseline.table_tag),
            table_mode_label(current.table_tag),
        ),
    )
    return [f"{label} differs ({left} vs {right})" for label, differs, left, right in parts if differs]


def bundle_variant_differences(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    return variant_differences(read_execution_variant(baseline), read_execution_variant(current))


def variants_comparable(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    return not bundle_variant_differences(baseline, current)


def require_comparable_variants(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> None:
    differences = bundle_variant_differences(baseline, current)
    if differences:
        raise IncomparableVariantsError(differences)


def read_platform_compute(platform: Mapping[str, Any]) -> Any:
    compute = platform.get("compute")
    if not isinstance(compute, Mapping) or "engine" not in compute or "product" in compute:
        return compute
    if str(platform.get("name", "")).strip().lower() != _ATHENA_PLATFORM_NAME:
        return compute
    return {("product" if key == "engine" else key): value for key, value in compute.items()}
