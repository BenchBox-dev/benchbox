from __future__ import annotations

import copy
import json
import os
from typing import Any, Mapping

from benchbox.platforms.base.format_capabilities import default_table_format
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.datagen_backend import PARQUET_CODECS
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV, TEXT_TABLE_FORMATS

_WITHOUT_PARQUET_DEFAULT = frozenset({"tpcdi", "semi_structured", "metadata_primitives"})


def with_default_table_format(
    benchmark_config: Any,
    platform_name: str | None,
    *,
    mode: str = "sql",
    attaches_tables: bool = False,
    platform_config: Mapping[str, Any] | None = None,
) -> Any:
    options = dict(benchmark_config.options or {})
    named = str(options.get("table_format") or "").strip().lower()
    if named:
        if named not in TEXT_TABLE_FORMATS:
            return benchmark_config
        del options["table_format"]
        options.pop("table_format_compression", None)
        return _with_options(benchmark_config, options)
    if (
        not platform_name
        or attaches_tables
        or benchmark_config.name in _WITHOUT_PARQUET_DEFAULT
        or (mode == "dataframe" and options.get("prefer_parquet") is False)
        or not _layout_writes_parquet(options)
    ):
        return benchmark_config
    table_format = default_table_format(
        platform_name,
        mode=mode,
        table_mode=str(options.get("table_mode") or "native"),
        platform_config=platform_config,
    )
    if table_format is None:
        return benchmark_config
    options["table_format"] = table_format
    options["table_format_compression"] = _parquet_codec(benchmark_config, options)
    return _with_options(benchmark_config, options)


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

    compressed = bool(getattr(benchmark_config, "compress_data", False))
    codec = options.get("table_format_compression")
    if codec is None and compressed and benchmark_config.compression_type != "none":
        codec = benchmark_config.compression_type
    codec = str(codec or DEFAULT_OUTPUT_COMPRESSION_TYPE).lower()
    advice = "or pass --table-format text to keep compressed delimited files"
    if codec not in PARQUET_CODECS:
        raise RunRefusedError(
            f"This platform reads Parquet by default and Parquet does not support {codec} compression. "
            f"Choose one of {', '.join(PARQUET_CODECS)}, {advice}."
        )
    if compressed and getattr(benchmark_config, "compression_level", None) is not None:
        raise RunRefusedError(
            "This platform reads Parquet by default and Parquet codecs take no compression level. "
            f"Remove the level, {advice}."
        )
    return codec
