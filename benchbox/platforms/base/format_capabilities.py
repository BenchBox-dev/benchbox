from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from benchbox.core.platform_manifest import PLATFORM_MANIFEST


@dataclass(frozen=True)
class PlatformFormatProfile:
    native: tuple[str, ...]
    external: tuple[str, ...] | None = None


_TEXT = ("tbl", "csv")
_PARQUET = ("parquet",)
_PARQUET_FIRST = (*_PARQUET, *_TEXT)
_TEXT_FIRST = ("tbl", *_PARQUET, "csv")
_STANDARD = PlatformFormatProfile(_TEXT_FIRST)
_DELIMITED = PlatformFormatProfile(_TEXT)
_DELTA_ICEBERG = ("delta", "iceberg")
_SPARK = PlatformFormatProfile((*_DELTA_ICEBERG, "hudi", *_PARQUET_FIRST))
_MANAGED_SPARK = PlatformFormatProfile((*_DELTA_ICEBERG, *_PARQUET_FIRST))
_TRINO = PlatformFormatProfile(("iceberg", "delta", *_PARQUET_FIRST), external=_PARQUET)

_PROFILES: dict[str, PlatformFormatProfile] = {
    "duckdb": PlatformFormatProfile((*_TEXT_FIRST, "ducklake", "vortex", *_DELTA_ICEBERG)),
    "hardcharger": PlatformFormatProfile((*_TEXT_FIRST, "ducklake", *_DELTA_ICEBERG)),
    "datafusion": PlatformFormatProfile((*_TEXT_FIRST, *_DELTA_ICEBERG, "vortex")),
    "clickhouse": _STANDARD,
    "clickhouse-cloud": PlatformFormatProfile(_TEXT_FIRST, external=("iceberg", *_PARQUET_FIRST)),
    "snowflake": PlatformFormatProfile(_TEXT_FIRST, external=("iceberg", "delta", *_PARQUET_FIRST)),
    "redshift": PlatformFormatProfile(_TEXT_FIRST, external=("delta", "iceberg", *_PARQUET_FIRST)),
    "glue": PlatformFormatProfile(_PARQUET),
    "postgresql": _STANDARD,
    "pg_duckdb": _STANDARD,
    "sqlite": _STANDARD,
    "athena": PlatformFormatProfile(_TEXT, external=("parquet",)),
    "firebolt": _DELIMITED,
    "synapse": PlatformFormatProfile(_TEXT, external=("parquet",)),
    "databend": _DELIMITED,
    "influxdb": _DELIMITED,
    "bigquery": PlatformFormatProfile(_PARQUET_FIRST, external=("delta", "iceberg", *_PARQUET_FIRST)),
    "databricks": PlatformFormatProfile(("delta", *_PARQUET_FIRST)),
    "trino": _TRINO,
    "presto": _TRINO,
    "spark": _SPARK,
    "emr-serverless": _SPARK,
    "dataproc": _SPARK,
    "dataproc-serverless": _SPARK,
    "synapse-spark": _MANAGED_SPARK,
    "athena-spark": PlatformFormatProfile((*_DELTA_ICEBERG, *_PARQUET_FIRST)),
    "fabric-lakehouse": PlatformFormatProfile(_PARQUET_FIRST),
    "fabric_dw": PlatformFormatProfile(_PARQUET_FIRST),
    "fabric-spark": _MANAGED_SPARK,
    "lakesail": PlatformFormatProfile(_PARQUET_FIRST),
    "quanton": PlatformFormatProfile(("iceberg", "hudi", "delta", *_PARQUET_FIRST)),
    "dask": _STANDARD,
    "doris": _STANDARD,
    "starrocks": _STANDARD,
    "singlestore": _STANDARD,
    "questdb": _STANDARD,
    "gizmosql": _STANDARD,
    "motherduck": PlatformFormatProfile(_PARQUET),
    "timescaledb": _STANDARD,
    "paradedb": _STANDARD,
    "citus": _STANDARD,
    "ducklake": PlatformFormatProfile((*_TEXT_FIRST, "ducklake", *_DELTA_ICEBERG), external=()),
    "starburst": PlatformFormatProfile((*_TEXT_FIRST, *_DELTA_ICEBERG), external=("parquet",)),
    "velox": _STANDARD,
    "pg-mooncake": _STANDARD,
    "snowpark-connect": _STANDARD,
    "pyspark": _STANDARD,
}

PLATFORM_FORMAT_PREFERENCES = {key: list(profile.native) for key, profile in _PROFILES.items()}

_STARBURST_NOTE = "Starburst table-folder loading was tested offline, not against a live server."

UNVERIFIED_SUPPORT_NOTES: dict[tuple[str, str], str] = {
    ("starburst", "delta"): _STARBURST_NOTE,
    ("starburst", "iceberg"): _STARBURST_NOTE,
    ("snowpark-connect", "parquet"): (
        "Parquet loading on Snowpark Connect is covered by offline loader tests only "
        "and has not been run against a live account."
    ),
}


def _fold_name(name: str) -> str:
    return name.lower().removesuffix("-df").removesuffix("adapter").replace("_", "-").replace(" ", "-")


def _platform_keys() -> dict[str, str]:
    shared = {
        "clickhouse-local": "clickhouse",
        "clickhouse-server": "clickhouse",
        "databricks-df": "databricks",
        "pg-duckdb": "pg_duckdb",
    }
    keys = {
        "clickhouse-(cloud)": "clickhouse-cloud",
        "clickhouse-(local)": "clickhouse",
        "clickhouse-(server)": "clickhouse",
        "fabric-warehouse": "fabric_dw",
        "firebolt-(core)": "firebolt",
        "firebolt-(cloud)": "firebolt",
        "influxdb-(core)": "influxdb",
        "influxdb-(cloud)": "influxdb",
        "pyspark-sql": "pyspark",
    }
    for entry in PLATFORM_MANIFEST:
        key = shared.get(entry.key, entry.key)
        keys[_fold_name(entry.key)] = key
        keys[_fold_name(entry.metadata["display_name"])] = key
        if entry.adapter:
            keys[_fold_name(entry.adapter.class_name)] = key
        for alias in entry.aliases:
            keys[_fold_name(alias.name)] = key
    return keys


_PLATFORM_KEYS = _platform_keys()


def normalize_platform_key(platform_name: str) -> str:
    name = platform_name.strip()
    key = _PLATFORM_KEYS.get(_fold_name(name))
    return key if key is not None else name.lower().removesuffix("-df").removesuffix("adapter")


def _config_value(platform_config: Mapping[str, Any] | None, key: str) -> Any:
    if not platform_config:
        return None
    return platform_config.get(key)


def _has_required_external_config(
    platform_key: str,
    format_name: str,
    platform_config: Mapping[str, Any] | None,
) -> bool:
    if platform_key == "snowflake":
        if not _config_value(platform_config, "staging_root"):
            return False
        if format_name == "iceberg":
            return bool(_config_value(platform_config, "iceberg_external_volume"))
        return True

    if platform_key == "bigquery":
        if not (_config_value(platform_config, "storage_bucket") or _config_value(platform_config, "staging_root")):
            return False
        if format_name in {"delta", "iceberg"}:
            return bool(_config_value(platform_config, "biglake_connection"))
        return True

    if platform_key == "redshift":
        if _config_value(platform_config, "external_table_action") != "create":
            return True
        if not (_config_value(platform_config, "s3_bucket") or _config_value(platform_config, "staging_root")):
            return False
        if format_name in {"delta", "iceberg"}:
            return bool(_config_value(platform_config, "iam_role"))
        return True

    if platform_key == "clickhouse-cloud":
        return bool(
            _config_value(platform_config, "s3_staging_url") or _config_value(platform_config, "gcs_staging_url")
        )

    return True


def get_supported_formats(
    platform_name: str,
    table_mode: str = "native",
    platform_config: Mapping[str, Any] | None = None,
) -> list[str]:
    key = normalize_platform_key(platform_name)
    profile = _PROFILES.get(key)
    if not profile:
        return []
    if profile.external is not None and (table_mode or "native").strip().lower() == "external":
        return [
            fmt
            for fmt in profile.external
            if fmt in profile.native or _has_required_external_config(key, fmt, platform_config)
        ]
    if key == "questdb" and _config_value(platform_config, "loading_method") == "ilp":
        return list(_TEXT)
    if key == "duckdb" and _config_value(platform_config, "requested_table_format") != "iceberg":
        return [fmt for fmt in profile.native if fmt != "iceberg"]
    return list(profile.native)


def get_preferred_format(
    platform_name: str,
    available_formats: list[str] | None = None,
    table_mode: str = "native",
    platform_config: Mapping[str, Any] | None = None,
) -> str:
    supported = get_supported_formats(platform_name, table_mode=table_mode, platform_config=platform_config)

    if available_formats:
        for fmt in supported:
            if fmt in available_formats:
                return fmt
        return available_formats[0] if available_formats else "tbl"

    return supported[0] if supported else "tbl"


def unverified_support_note(platform_name: str, format_name: str) -> str | None:
    return UNVERIFIED_SUPPORT_NOTES.get((normalize_platform_key(platform_name), format_name))
