from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.manifest import load_manifest
from benchbox.core.runner.runner import _loaded_table_codec, _run_format_conversion
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_manifest import DataGenerationManifest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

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


def _benchbox_run(directory: Path, *args: str) -> dict:
    out = directory / "out"
    result = CliRunner().invoke(
        cli,
        ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"]
        + ["--output", str(out), *args],
    )
    assert result.exit_code == 0, result.output
    newest = max((directory / "results").glob("tpch_*.json"), key=lambda path: path.stat().st_mtime_ns)
    return json.loads(newest.read_text(encoding="utf-8"))["config"]


@pytest.mark.parametrize(
    ("generate_format", "load_args", "loaded_codec"),
    [
        ("delta:snappy", ["--table-format", "delta", "--table-mode", "external"], "zstd"),
        ("delta:snappy", ["--table-format", "delta:snappy", "--table-mode", "external"], "snappy"),
        ("parquet:snappy", ["--table-format", "parquet:snappy"], "snappy"),
    ],
)
def test_a_load_run_records_the_codec_of_the_data_it_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generate_format: str, load_args: list[str], loaded_codec: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))
    _benchbox_run(tmp_path, "--phases", "generate", "--table-format", generate_format)

    config = _benchbox_run(tmp_path, "--phases", "load,power", "--queries", "6", *load_args)

    assert config["table_format_compression"] == loaded_codec
    assert _footer_codecs(tmp_path) == {loaded_codec.upper()}


def test_a_run_on_a_reused_database_records_no_codec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))
    first = _benchbox_run(tmp_path, "--phases", "generate,load,power", "--queries", "6", "--table-format", "parquet")

    second = _benchbox_run(tmp_path, "--phases", "load,power", "--queries", "6", "--table-format", "parquet")

    assert first["table_format_compression"] == "zstd"
    assert second.get("table_format_compression") is None


def test_an_older_vortex_manifest_records_no_codec(tmp_path: Path) -> None:
    source = tmp_path / "orders.vortex"
    source.write_bytes(b"x")
    manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="tpch", scale_factor=0.01)
    manifest.add_entry("orders", source, row_count=1, size_bytes=1, format="vortex", metadata={"compression": "snappy"})
    manifest.write()

    codec = _loaded_table_codec(SimpleNamespace(output_dir=tmp_path), {"table_format": "vortex"}, "duckdb", None)

    assert codec is None
