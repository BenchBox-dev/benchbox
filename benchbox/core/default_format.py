from __future__ import annotations

import copy
import json
import os
from typing import Any, Mapping

from benchbox.core.native_dialects import declared_value_dialect
from benchbox.core.platform_config import config_attaches_external_tables
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.platforms.base.format_capabilities import (
    default_table_format,
    get_supported_formats,
    normalize_platform_key,
)
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.datagen_backend import PARQUET_CODECS
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    TEXT_TABLE_FORMATS,
)

_PARQUET_SOURCE_BENCHMARKS = frozenset({"joinorder", "tpcds_obt", "semi_structured"})
_WITHOUT_PARQUET_DEFAULT = _PARQUET_SOURCE_BENCHMARKS | {"tpcdi", "metadata_primitives"}


def refuse_unscannable_external_text(
    benchmark_config: Any,
    platform_name: Any,
    *,
    mode: str | None,
    platform_config: Mapping[str, Any] | None = None,
) -> None:
    options = benchmark_config.options or {}
    name = str(platform_name or "").lower()
    if (
        str(options.get("table_mode")).lower() != "external"
        or str(options.get("table_format")).lower() not in TEXT_TABLE_FORMATS
        or benchmark_config.name in _PARQUET_SOURCE_BENCHMARKS
        or mode == "dataframe"
        or name.endswith("-df")
        or _attaches_tables(name, "external", platform_config)
    ):
        return
    supported = get_supported_formats(name, table_mode="external", platform_config=platform_config)
    remedy = "Use --table-format parquet."
    if supported and TEXT_TABLE_FORMATS.isdisjoint(supported):
        reason = f"{platform_name} external mode cannot read text files."
    elif normalize_platform_key(name) != "datafusion":
        return
    elif declared_value_dialect(benchmark_config.name).get("csv_null_marker"):
        reason = "DataFusion external mode cannot apply the null marker in this benchmark's text."
    elif benchmark_config.compress_data and benchmark_config.compression_type != "none":
        reason = "DataFusion external mode cannot scan compressed text files."
        remedy = "Use --table-format parquet or --compression none."
    else:
        return

    from benchbox.core.run_service import RunRefusedError

    raise RunRefusedError(f"{reason} {remedy}")


def with_default_table_format(
    benchmark_config: Any,
    platform_name: str | None,
    *,
    mode: str = "sql",
    platform_config: Mapping[str, Any] | None = None,
) -> Any:
    options = dict(benchmark_config.options or {})
    target = options.get("format_target")
    if not platform_name and target:
        platform_name = str(target["platform"])
        platform_config = target.get("options")
        mode = _target_mode(platform_name, target.get("mode"))
    named = str(options.get("table_format") or "").strip().lower()
    if named:
        if named not in TEXT_TABLE_FORMATS:
            return benchmark_config
        del options["table_format"]
        options.pop("table_format_compression", None)
        return _with_options(benchmark_config, options)
    table_mode = str(options.get("table_mode") or "native").lower()
    if (
        not platform_name
        or _attaches_tables(platform_name, table_mode, platform_config)
        or benchmark_config.name in _WITHOUT_PARQUET_DEFAULT
        or (mode == "dataframe" and options.get("prefer_parquet") is False)
        or not _layout_writes_parquet(options)
    ):
        return benchmark_config
    table_format = default_table_format(
        platform_name,
        mode=mode,
        table_mode=table_mode,
        platform_config=platform_config,
    )
    if table_format is None:
        return benchmark_config
    options["table_format"] = table_format
    options["table_format_compression"] = _parquet_codec(benchmark_config, options)
    return _with_options(benchmark_config, options)


def _target_mode(platform_name: str, mode: str | None) -> str:
    base = platform_name.lower().removesuffix("-df")
    if mode == "dataframe" or platform_name.lower().endswith("-df"):
        return "dataframe"
    return mode or PlatformRegistry.get_default_mode(base)


def _attaches_tables(platform_name: str, table_mode: str, platform_config: Mapping[str, Any] | None) -> bool:
    return table_mode == "external" and config_attaches_external_tables(
        platform_name, {**(platform_config or {}), "table_mode": table_mode}
    )


def _with_options(benchmark_config: Any, options: dict[str, Any]) -> Any:
    updated = copy.copy(benchmark_config)
    updated.options = options
    return updated


def _layout_writes_parquet(options: Mapping[str, Any]) -> bool:
    environment = os.getenv(DATA_ORGANIZATION_ENV)
    layouts = (options.get("data_organization"), json.loads(environment) if environment else None)
    return all((layout or {}).get("output_format") in (None, "parquet") for layout in layouts)


def _parquet_codec(benchmark_config: Any, options: Mapping[str, Any]) -> str:
    from benchbox.core.run_service import RunRefusedError

    typed = bool(options.get("compression_typed"))
    compressed = bool(getattr(benchmark_config, "compress_data", False))
    codec = options.get("table_format_compression")
    if codec is None and compressed and benchmark_config.compression_type != "none":
        codec = benchmark_config.compression_type
    codec = str(codec or DEFAULT_OUTPUT_COMPRESSION_TYPE).lower()
    advice = "or pass --table-format text to keep compressed delimited files"
    if codec not in PARQUET_CODECS:
        if not typed:
            return DEFAULT_OUTPUT_COMPRESSION_TYPE
        raise RunRefusedError(
            f"This platform reads Parquet by default and Parquet does not support {codec} compression. "
            f"Choose one of {', '.join(PARQUET_CODECS)}, {advice}."
        )
    if typed and compressed and getattr(benchmark_config, "compression_level", None) is not None:
        raise RunRefusedError(
            "This platform reads Parquet by default and Parquet codecs take no compression level. "
            f"Remove the level, {advice}."
        )
    return codec
