from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats
from benchbox.core.runner import conversion as conv_module, runner
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.format_converters import ConversionOptions, ConversionResult
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class _FakeConverter:
    def __init__(self, output_file: Path):
        self._output_file = output_file

    def convert(self, source_files, table_name, schema, options):
        return ConversionResult(
            output_files=[self._output_file],
            row_count=3,
            source_size_bytes=300,
            output_size_bytes=100,
            source_format="tbl",
            converted_at="2026-02-09T00:00:00Z",
            conversion_options={"compression": options.compression if options else "snappy"},
            metadata={"row_groups": 1},
        )


def _build_manifest_with_tbl() -> ManifestV2:
    return ManifestV2(
        benchmark="tpch",
        scale_factor=0.01,
        tables={
            "customer": TableFormats(
                formats={
                    "tbl": [
                        ConvertedFileEntry(path="customer.tbl", size_bytes=10, row_count=1),
                    ]
                }
            )
        },
        format_preference=["tbl"],
    )


def test_get_converter_and_unknown_format_error():
    orchestrator = FormatConversionOrchestrator()

    assert orchestrator._get_converter("parquet") is not None
    with pytest.raises(ValueError, match="Unknown format"):
        orchestrator._get_converter("bogus")


def test_get_source_files_prefers_tbl_and_fallback(tmp_path):
    orchestrator = FormatConversionOrchestrator()
    manifest = _build_manifest_with_tbl()

    files = orchestrator._get_source_files(manifest, "customer", tmp_path)
    assert files == [tmp_path / "customer.tbl"]

    manifest.tables["customer"] = TableFormats(
        formats={"parquet": [ConvertedFileEntry(path="customer.parquet", size_bytes=10, row_count=1)]}
    )
    files = orchestrator._get_source_files(manifest, "customer", tmp_path)
    assert files == [tmp_path / "customer.parquet"]


def test_update_manifest_with_results_adds_target_format_and_preference(tmp_path):
    orchestrator = FormatConversionOrchestrator()
    manifest = _build_manifest_with_tbl()
    output_file = tmp_path / "customer.parquet"
    output_file.touch()

    results = {
        "customer": ConversionResult(
            output_files=[output_file],
            row_count=1,
            source_size_bytes=10,
            output_size_bytes=5,
            source_format="tbl",
            converted_at="2026-02-09T00:00:00Z",
            conversion_options={"compression": "snappy"},
            metadata={"row_groups": 1},
        )
    }

    orchestrator._update_manifest_with_results(manifest, results, target_format="parquet", output_dir=tmp_path)
    assert "parquet" in manifest.tables["customer"].formats
    assert manifest.format_preference[0] == "parquet"


def test_convert_benchmark_tables_happy_path(monkeypatch, tmp_path):
    manifest = _build_manifest_with_tbl()
    source_file = tmp_path / "customer.tbl"
    source_file.write_text("1|a|\n")
    output_file = tmp_path / "customer.parquet"
    output_file.write_text("dummy")

    orchestrator = FormatConversionOrchestrator()
    orchestrator._converters = {"parquet": _FakeConverter(output_file)}

    monkeypatch.setattr(conv_module, "load_manifest", lambda _: manifest)
    captured = {"written": False}
    monkeypatch.setattr(conv_module, "write_manifest", lambda _manifest, _path: captured.__setitem__("written", True))

    results = orchestrator.convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="parquet",
        schemas={"customer": {"columns": [{"name": "c_custkey", "type": "INTEGER"}]}},
        options=ConversionOptions(compression="snappy"),
    )

    assert "customer" in results
    assert captured["written"] is True


def test_convert_benchmark_tables_refuses_a_repeated_source_file(tmp_path):
    (tmp_path / "customer.tbl").write_text("1|\n", encoding="utf-8")
    entry = {"path": "customer.tbl", "size_bytes": 3, "row_count": 1}
    manifest_path = tmp_path / MANIFEST_FILENAME
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "benchmark": "tpch",
                "scale_factor": 0.01,
                "format_preference": ["tbl"],
                "tables": {"customer": {"formats": {"tbl": [entry, entry]}}},
            }
        ),
        encoding="utf-8",
    )
    schemas = {"customer": {"columns": [{"name": "id", "type": "INTEGER"}]}}

    with pytest.raises(ValueError, match=r"'customer'.*customer\.tbl.*more than once"):
        FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)

    assert not list(tmp_path.rglob("*.parquet"))


def test_convert_benchmark_tables_converts_again_from_parquet_when_target_exists(monkeypatch, tmp_path):
    source_file = tmp_path / "title.parquet"
    source_file.write_text("parquet")
    output_dir = tmp_path / "title_delta"
    output_dir.mkdir()
    manifest = ManifestV2(
        benchmark="joinorder",
        scale_factor=1.0,
        tables={
            "title": TableFormats(
                formats={
                    "delta": [ConvertedFileEntry(path="title_delta", size_bytes=0, row_count=3)],
                    "parquet": [ConvertedFileEntry(path="title.parquet", size_bytes=7, row_count=3)],
                }
            )
        },
        format_preference=["delta", "parquet"],
    )
    sources: list[list[Path]] = []

    class _RecordingConverter(_FakeConverter):
        def convert(self, source_files, table_name, schema, options):
            sources.append(list(source_files))
            return super().convert(source_files, table_name, schema, options)

    orchestrator = FormatConversionOrchestrator()
    orchestrator._converters = {"delta": _RecordingConverter(output_dir)}
    monkeypatch.setattr(conv_module, "load_manifest", lambda _: manifest)
    monkeypatch.setattr(conv_module, "write_manifest", lambda *_args: None)

    results = orchestrator.convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="delta",
        schemas={"title": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        options=ConversionOptions(compression="snappy"),
    )

    assert "title" in results
    assert sources == [[source_file]]


def test_format_preference_moves_existing_format_to_position_zero(tmp_path):
    orchestrator = FormatConversionOrchestrator()
    manifest = _build_manifest_with_tbl()

    manifest.format_preference = ["vortex", "delta", "tbl"]

    output_file = tmp_path / "customer.delta"
    output_file.touch()

    results = {
        "customer": ConversionResult(
            output_files=[output_file],
            row_count=1,
            source_size_bytes=10,
            output_size_bytes=5,
            source_format="tbl",
            converted_at="2026-03-04T00:00:00Z",
            conversion_options={"compression": "snappy"},
            metadata={},
        )
    }

    orchestrator._update_manifest_with_results(manifest, results, target_format="delta", output_dir=tmp_path)

    assert manifest.format_preference[0] == "delta"
    assert manifest.format_preference.count("delta") == 1


def test_format_preference_inserts_new_format_at_position_zero(tmp_path):
    orchestrator = FormatConversionOrchestrator()
    manifest = _build_manifest_with_tbl()

    output_file = tmp_path / "customer.iceberg"
    output_file.touch()

    results = {
        "customer": ConversionResult(
            output_files=[output_file],
            row_count=1,
            source_size_bytes=10,
            output_size_bytes=5,
            source_format="tbl",
            converted_at="2026-03-04T00:00:00Z",
            conversion_options={"compression": "snappy"},
            metadata={},
        )
    }

    orchestrator._update_manifest_with_results(manifest, results, target_format="iceberg", output_dir=tmp_path)

    assert manifest.format_preference[0] == "iceberg"


def test_source_entries_are_ordered_numerically_by_chunk_index():
    orchestrator = FormatConversionOrchestrator()
    names = [f"lineitem.tbl.{index}" for index in (1, 10, 11, 2, 3, 4, 5, 6, 7, 8, 9)]
    manifest = ManifestV2(
        benchmark="tpch",
        scale_factor=1.0,
        tables={
            "lineitem": TableFormats(
                formats={"tbl": [ConvertedFileEntry(path=name, size_bytes=1, row_count=1) for name in names]}
            )
        },
        format_preference=["tbl"],
    )

    ordered = [entry.path for entry in orchestrator._get_source_entries(manifest, "lineitem")]

    assert ordered == [f"lineitem.tbl.{index}" for index in range(1, 12)]


@pytest.mark.parametrize("earlier_formats", [(), ("delta", "vortex")], ids=["parquet-only", "after-directory-formats"])
def test_convert_benchmark_tables_skips_already_parquet_only_tables(monkeypatch, tmp_path, earlier_formats):
    import pyarrow as pa
    import pyarrow.parquet as pq

    canonical_file = tmp_path / "title.parquet"
    pq.write_table(pa.table({"id": list(range(10))}), canonical_file)
    original_bytes = canonical_file.read_bytes()
    manifest = ManifestV2(
        benchmark="joinorder",
        scale_factor=1.0,
        tables={
            "title": TableFormats(
                formats={
                    **{
                        name: [ConvertedFileEntry(path=f"title_{name}", size_bytes=0, row_count=10)]
                        for name in earlier_formats
                    },
                    "parquet": [
                        ConvertedFileEntry(path="title.parquet", size_bytes=len(original_bytes), row_count=10),
                    ],
                }
            )
        },
        format_preference=["parquet"],
    )

    orchestrator = FormatConversionOrchestrator()
    monkeypatch.setattr(conv_module, "load_manifest", lambda _: manifest)
    wrote = {"called": False}
    monkeypatch.setattr(conv_module, "write_manifest", lambda *_args: wrote.__setitem__("called", True))

    results = orchestrator.convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="parquet",
        schemas={"title": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        options=ConversionOptions(compression="snappy"),
    )

    assert results == {}
    assert wrote["called"] is False
    assert canonical_file.read_bytes() == original_bytes

    with pytest.raises(RuntimeError, match="without delimited source files"):
        orchestrator.convert_benchmark_tables(
            manifest_path=tmp_path / "_datagen_manifest.json",
            output_dir=tmp_path,
            target_format="parquet",
            schemas={"title": {"columns": [{"name": "id", "type": "INTEGER"}]}},
            options=ConversionOptions(compression="snappy", partition_cols=["id"]),
        )
    assert canonical_file.read_bytes() == original_bytes

    pq.write_table(pa.table({"id": list(range(4))}), canonical_file)
    with pytest.raises(RuntimeError, match="row count mismatch"):
        orchestrator.convert_benchmark_tables(
            manifest_path=tmp_path / "_datagen_manifest.json",
            output_dir=tmp_path,
            target_format="parquet",
            schemas={"title": {"columns": [{"name": "id", "type": "INTEGER"}]}},
            options=ConversionOptions(compression="snappy"),
        )

    canonical_file.write_bytes(b"not-a-parquet-file")
    with pytest.raises(RuntimeError, match="Failed to validate"):
        orchestrator.convert_benchmark_tables(
            manifest_path=tmp_path / "_datagen_manifest.json",
            output_dir=tmp_path,
            target_format="parquet",
            schemas={"title": {"columns": [{"name": "id", "type": "INTEGER"}]}},
            options=ConversionOptions(compression="snappy"),
        )


def _native_config(name: str, **options):
    wheel = pytest.importorskip("benchbox_datagen")
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=0.01,
        options={"datagen_backend": "native", "datagen_backend_version": wheel.__version__, **options},
    )


def _native_benchmark(config: BenchmarkConfig, directory: Path):
    return get_benchmark_instance(config, benchmark_class=get_core_benchmark_class(config.name), output_dir=directory)


def _table_paths(tables) -> list[Path]:
    return [Path(path) for value in tables.values() for path in (value if isinstance(value, list) else [value])]


def test_data_generation_phase_points_benchmark_tables_at_converted_files(tmp_path: Path):
    pytest.importorskip("deltalake")
    config = _native_config("ssb", table_format="delta")
    benchmark = _native_benchmark(config, tmp_path)

    runner._run_data_generation_phase(
        benchmark, config, runner.LifecyclePhases(generate=True), runner.ValidationOptions(), None, None, []
    )

    paths = _table_paths(benchmark.tables)
    assert set(benchmark.tables) == {"customer", "date", "lineorder", "part", "supplier"}
    assert all((path / "_delta_log").is_dir() for path in paths), paths


def test_changed_layout_and_missing_manifest_are_reported_differently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    messages: list[str] = []
    monkeypatch.setattr(runner, "emit", lambda message, *args, **kwargs: messages.append(message))
    config = _native_config("tpch")

    def ensure(column: str) -> list[str]:
        layout = {"table_partition_configs": {"orders": [column]}, "physical_partitioning": True}
        monkeypatch.setenv(DATA_ORGANIZATION_ENV, json.dumps(layout))
        messages.clear()
        assert runner._ensure_data_generated(_native_benchmark(config, tmp_path), config) == (True, False)
        return list(messages)

    differs = "Cached data configuration differs from this benchmark"

    ensure("o_orderstatus")
    changed = ensure("o_orderpriority")
    (tmp_path / MANIFEST_FILENAME).unlink()
    missing = ensure("o_orderpriority")

    assert changed[0].startswith(differs)
    assert missing[0] == "Generating benchmark data..."
    assert not any(message.startswith(differs) for message in missing)


def test_iceberg_conversion_of_a_sibling_folder_table_records_the_path_written(tmp_path):
    pytest.importorskip("pyiceberg", reason="iceberg conversion needs pyiceberg")
    source = tmp_path / "tpch" / "customer.tbl"
    source.parent.mkdir()
    source.write_text("1|\n2|\n", encoding="utf-8")
    own = tmp_path / "write_primitives"
    own.mkdir()
    manifest = _build_manifest_with_tbl()
    manifest.tables["customer"].formats["tbl"][0].path = "../tpch/customer.tbl"
    manifest.tables["customer"].formats["tbl"][0].size_bytes = source.stat().st_size
    manifest.tables["customer"].formats["tbl"][0].row_count = 2
    manifest_path = own / MANIFEST_FILENAME
    conv_module.write_manifest(manifest, manifest_path)

    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=manifest_path,
        output_dir=own,
        target_format="iceberg",
        schemas={"customer": {"columns": [{"name": "c_custkey", "type": "INTEGER"}]}},
        options=ConversionOptions(compression="snappy"),
    )

    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))["tables"]["customer"]["formats"]["iceberg"][0][
        "path"
    ]
    assert (own / recorded).is_dir()


def test_a_stopped_repeat_conversion_withdraws_the_stamp_of_the_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = _build_manifest_with_tbl()
    manifest.tables["orders"] = TableFormats(formats={"tbl": [ConvertedFileEntry("orders.tbl", 6, 2)]})
    for table in manifest.tables:
        (tmp_path / f"{table}.tbl").write_text("1|\n2|\n", encoding="utf-8")
        manifest.tables[table].formats["tbl"][0].row_count = 2
    manifest_path = tmp_path / MANIFEST_FILENAME
    conv_module.write_manifest(manifest, manifest_path)

    def convert(row_group_size: int) -> dict:
        FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=manifest_path,
            output_dir=tmp_path,
            target_format="parquet",
            schemas={table: {"columns": [{"name": "k", "type": "INTEGER"}]} for table in manifest.tables},
            options=ConversionOptions(row_group_size=row_group_size),
        )
        return json.loads(manifest_path.read_text(encoding="utf-8"))

    first = convert(1000)
    assert first["parquet_row_group_size"] == 1000

    write = conv_module.ParquetConverter.convert

    def stop_at_orders(self, *args, **kwargs):
        if kwargs["table_name"] == "orders":
            raise KeyboardInterrupt("stopped")
        return write(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(conv_module.ParquetConverter, "convert", stop_at_orders)
        with pytest.raises(KeyboardInterrupt):
            convert(2000)

    stopped = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "parquet" not in stopped["format_preference"]
    assert not {"parquet_writer", "parquet_row_group_size", "parquet_data_generation_identity_hash"} & stopped.keys()
    assert convert(1000)["parquet_data_generation_identity_hash"] == first["parquet_data_generation_identity_hash"]
