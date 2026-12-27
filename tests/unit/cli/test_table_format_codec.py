from __future__ import annotations

import types

import click
import pytest

from benchbox.cli.composite_params import CompressionConfig, TableFormatConfig
from benchbox.cli.run_platform_resolution import (
    _refuse_parquet_codec_for_delimited_files,
    _resolve_table_format_compression,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _namespace(
    table_format: str | None, compression: str | None, benchmark: str = "tpch", backend: str | None = "native"
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        benchmark=benchmark,
        datagen_backend=backend,
        scale=0.01,
        table_format=TableFormatConfig.parse(table_format),
        requested_compression=CompressionConfig.parse(compression) if compression is not None else None,
        presort=None,
        file_layout=None,
    )


@pytest.mark.parametrize(
    "table_format, compression, expected",
    [
        ("parquet", None, "zstd"),
        ("parquet:zstd", None, "zstd"),
        ("parquet", "gzip", "gzip"),
        ("parquet", "snappy", "snappy"),
        ("parquet", "none", "none"),
        ("parquet:zstd", "zstd", "zstd"),
        ("delta", "gzip", "gzip"),
        ("iceberg", "none", "none"),
        ("delta:snappy", None, "snappy"),
        ("vortex", "gzip", "zstd"),
        (None, None, "zstd"),
    ],
)
def test_the_parquet_codec_comes_only_from_explicit_choices(
    table_format: str | None, compression: str | None, expected: str
) -> None:
    assert _resolve_table_format_compression(_namespace(table_format, compression)) == expected


@pytest.mark.parametrize(
    "table_format, compression, message",
    [
        ("parquet:zstd", "gzip", "Conflicting Parquet codecs"),
        ("parquet", "xz", "supported Parquet codecs: snappy, gzip, zstd, none"),
        ("parquet", "bzip2", "supported Parquet codecs: snappy, gzip, zstd, none"),
        ("parquet", "zstd:3", "take no compression level"),
        ("delta:zstd", "gzip", "Conflicting Parquet codecs"),
        ("iceberg", "zstd:3", "take no compression level"),
    ],
)
def test_unusable_codec_requests_are_rejected_with_the_supported_codecs(
    table_format: str | None, compression: str | None, message: str
) -> None:
    with pytest.raises(click.BadParameter, match=message):
        _resolve_table_format_compression(_namespace(table_format, compression))


@pytest.mark.parametrize("table_format, codec", [("vortex", "snappy"), (None, "xz"), ("delta", "zstd"), (None, "gzip")])
def test_delimited_files_take_no_codec_that_only_tables_support(table_format: str | None, codec: str) -> None:
    request = _namespace(table_format, None)
    request.requested_compression = CompressionConfig.parse(codec)
    if codec in {"zstd", "gzip"}:
        _refuse_parquet_codec_for_delimited_files(request)
        return
    with pytest.raises(click.BadParameter, match="Valid types: zstd, gzip, none"):
        _refuse_parquet_codec_for_delimited_files(request)


@pytest.mark.parametrize("suite", ["tpc-h", "TPC_DS", "star_schema", "datavault"])
def test_an_unused_compression_level_is_refused_for_every_name_of_a_direct_suite(suite: str) -> None:
    with pytest.raises(click.BadParameter, match="take no compression level"):
        _resolve_table_format_compression(_namespace("parquet", "zstd:9", suite, None))


@pytest.mark.parametrize("suite, backend", [("tpch", "legacy"), ("write_primitives", None)])
def test_a_codec_for_delimited_files_is_not_the_codec_of_the_converted_tables(suite: str, backend: str | None) -> None:
    assert _resolve_table_format_compression(_namespace("delta", "gzip", suite, backend)) == "zstd"


@pytest.mark.parametrize("suite, backend", [("tpch", "legacy"), ("datavault", "legacy")])
def test_a_compression_level_is_accepted_while_delimited_files_are_written_first(suite: str, backend: str) -> None:
    assert _resolve_table_format_compression(_namespace("parquet", "zstd:3", suite, backend)) == "zstd"


def test_only_an_explicit_codec_in_the_table_format_is_flagged() -> None:
    assert TableFormatConfig.parse("parquet:gzip").compression_explicit
    assert not TableFormatConfig.parse("parquet").compression_explicit
