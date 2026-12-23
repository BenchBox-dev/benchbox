from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from benchbox.core.manifest import load_manifest, write_manifest
from benchbox.core.runner.runner import _run_format_conversion
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_manifest import DataGenerationManifest

SCHEMA = {"orders": {"name": "orders", "columns": [{"name": "o_orderkey", "type": "BIGINT"}]}}


def _dataset(directory: Path) -> SimpleNamespace:
    source = directory / "orders.tbl"
    source.write_text("1|\n2|\n3|\n", encoding="utf-8")
    manifest = DataGenerationManifest(output_dir=directory, benchmark="tpch", scale_factor=0.01)
    manifest.add_entry("orders", source, row_count=3, size_bytes=source.stat().st_size)
    manifest.write()
    return SimpleNamespace(output_dir=directory, get_schema=lambda: SCHEMA)


def _convert(benchmark: SimpleNamespace, table_format: str, codec: str | None = None) -> BenchmarkConfig:
    options = {"table_format": table_format, **({"table_format_compression": codec} if codec else {})}
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options=options)
    _run_format_conversion(benchmark, config)
    return config


def _footer_codecs(directory: Path) -> set[str]:
    files = [path for path in directory.rglob("*.parquet") if "_delta_log" not in path.parts]
    assert files
    codecs = set()
    for path in files:
        metadata = pq.read_metadata(path)
        codecs.update(metadata.row_group(i).column(0).compression for i in range(metadata.num_row_groups))
    return codecs


def _manifest_codecs(directory: Path, table_format: str) -> set[str]:
    manifest = load_manifest(directory / "_datagen_manifest.json")
    return {
        entry.metadata.get("compression", entry.compression)
        for entry in manifest.tables["orders"].formats[table_format]
    }


@pytest.mark.parametrize("table_format", ["parquet", "delta", "iceberg"])
@pytest.mark.parametrize(
    ("codec", "footer"),
    [(None, "ZSTD"), ("snappy", "SNAPPY"), ("gzip", "GZIP"), ("none", "UNCOMPRESSED")],
)
def test_converted_tables_are_zstd_unless_a_codec_is_named(
    tmp_path: Path, table_format: str, codec: str | None, footer: str
) -> None:
    _convert(_dataset(tmp_path), table_format, codec)

    assert _footer_codecs(tmp_path) == {footer}
    assert _manifest_codecs(tmp_path, table_format) == {codec or "zstd"}


def test_converted_parquet_left_in_snappy_is_rewritten_as_zstd(tmp_path: Path) -> None:
    benchmark = _dataset(tmp_path)
    _convert(benchmark, "parquet", "snappy")

    _convert(benchmark, "parquet")

    assert _footer_codecs(tmp_path) == {"ZSTD"}
    assert _manifest_codecs(tmp_path, "parquet") == {"zstd"}


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_kept_snappy_table_is_recorded_as_snappy(tmp_path: Path, table_format: str) -> None:
    benchmark = _dataset(tmp_path)
    _convert(benchmark, table_format, "snappy")
    path = tmp_path / "_datagen_manifest.json"
    manifest = load_manifest(path)
    del manifest.tables["orders"].formats["tbl"]
    write_manifest(manifest, path)
    (tmp_path / "orders.tbl").unlink()

    config = _convert(benchmark, table_format)

    assert config.options["table_format_compression"] == "snappy"
    assert _footer_codecs(tmp_path) == {"SNAPPY"}
