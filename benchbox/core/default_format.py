from __future__ import annotations

import copy
import json
import os
from typing import Any, Mapping

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.platform_config import config_attaches_external_tables
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.platforms.base.format_capabilities import default_table_format
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.datagen_backend import PARQUET_CODECS
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    OPEN_TABLE_FORMATS,
    TEXT_TABLE_FORMATS,
    requested_layouts,
)
from benchbox.utils.path_utils import DATASET_LAYOUT_SUFFIX

_WITHOUT_PARQUET_DEFAULT = frozenset({"tpcdi", "semi_structured", "metadata_primitives"})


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


def dataset_table_format(benchmark: Any, options: Mapping[str, Any]) -> str | None:
    named = str(options.get("table_format") or "").strip().lower()
    if named in TEXT_TABLE_FORMATS:
        named = ""
    for config in requested_layouts(benchmark):
        if isinstance(config, Mapping):
            config = DataOrganizationConfig.from_dict(dict(config))
        if not isinstance(config, DataOrganizationConfig) or config.output_format == "text":
            continue
        if any(
            (
                config.sort_columns,
                config.partition_by,
                config.cluster_by,
                config.table_configs,
                config.table_partition_configs,
                config.table_cluster_configs,
            )
        ):
            return f"{named or config.output_format}{DATASET_LAYOUT_SUFFIX}"
        if not named and config.output_format in OPEN_TABLE_FORMATS:
            return config.output_format
    return named or None
