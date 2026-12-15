from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats
from benchbox.core.runner import conversion as conv_module
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.utils.format_converters import ConversionOptions, ConversionResult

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


def test_conversion_cannot_record_an_external_output_by_basename(tmp_path):
    manifest = _build_manifest_with_tbl()
    output = tmp_path / "customer.parquet"
    output.touch()
    result = _FakeConverter(output).convert([], "customer", {}, ConversionOptions())
    with pytest.raises(ValueError):
        FormatConversionOrchestrator()._update_manifest_with_results(
            manifest, {"customer": result}, "parquet", tmp_path / "run"
        )
    assert "parquet" not in manifest.tables["customer"].formats


@pytest.mark.parametrize("target", ["delta", "iceberg"])
@pytest.mark.parametrize("benchmark_id", ["tpch", "ssb"])
def test_published_lake_directory_is_bound_to_its_contents(target, benchmark_id, tmp_path):
    import shutil

    from benchbox.core.manifest import write_manifest
    from benchbox.utils.data_validation import validate_tpc_artifacts
    from benchbox.utils.datagen_manifest import load_manifest

    manifest = _build_manifest_with_tbl()
    manifest.benchmark = benchmark_id
    manifest.extra_fields["data_organization"] = {
        "version": conv_module.NATIVE_ORGANIZATION_VERSION,
        "format": target,
        "tables": {"customer": {}},
    }
    directory = tmp_path / "customer"
    if target == "iceberg":
        import pyarrow as pa

        pytest.importorskip("pyiceberg.catalog.sql")
        from benchbox.utils.format_converters.iceberg_converter import IcebergConverter

        IcebergConverter().write_arrow_table(pa.table({"id": [1]}), "customer", tmp_path, "snappy")
        member = next(directory.rglob("*.parquet"))
    else:
        directory.mkdir()
        member = directory / "part.parquet"
        member.write_bytes(b"abc")
    conversion = _FakeConverter(directory).convert([], "customer", {}, ConversionOptions())
    FormatConversionOrchestrator()._update_manifest_with_results(manifest, {"customer": conversion}, target, tmp_path)
    path = tmp_path / "_datagen_manifest.json"
    write_manifest(manifest, path)
    published = load_manifest(path)
    assert validate_tpc_artifacts(tmp_path, published) is None
    if target == "iceberg":
        copied = tmp_path / "copy"
        shutil.copytree(directory, copied / "customer")
        assert "outside table directory" in validate_tpc_artifacts(copied, published)
        write_manifest(manifest, copied / path.name)
        for count in (False, True):
            with pytest.raises(ValueError, match="outside table directory"):
                FormatConversionOrchestrator().convert_benchmark_tables(
                    copied / path.name, copied, "iceberg", {}, ConversionOptions(validate_row_count=count)
                )
    member.write_bytes(b"xyz")
    assert "digest mismatch" in validate_tpc_artifacts(tmp_path, published)


def test_mixed_legacy_tpcds_conversion_preserves_organized_cache_integrity(tmp_path):
    import hashlib
    import json
    from types import SimpleNamespace

    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core.runner.runner import _run_format_conversion, _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.utils.data_validation import BenchmarkDataValidator, TableExpectation
    from benchbox.utils.datagen_version import PARQUET_WRITER, current_datagen_stamp
    from benchbox.utils.native_datagen import NATIVE_ORGANIZATION_VERSION

    organized = tmp_path / "store_sales.parquet"
    pq.write_table(pa.table({"id": [1]}), organized)
    original = organized.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    source = tmp_path / "customer.dat"
    source.write_text("1|\n", encoding="utf-8")
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                **current_datagen_stamp("tpcds", backend="legacy"),
                "version": 2,
                "benchmark": "tpcds",
                "scale_factor": 1.0,
                "data_organization": {
                    "version": NATIVE_ORGANIZATION_VERSION,
                    "format": "parquet",
                    "tables": {"store_sales": {}},
                },
                "format_preference": ["parquet", "tbl"],
                "tables": {
                    "store_sales": {
                        "formats": {
                            "parquet": [
                                {
                                    "path": organized.name,
                                    "size_bytes": len(original),
                                    "row_count": 1,
                                    "sha256": digest,
                                    "metadata": {
                                        "parquet_writer": PARQUET_WRITER,
                                        "row_group_size": 1,
                                        "compression": "snappy",
                                    },
                                }
                            ]
                        }
                    },
                    "customer": {
                        "formats": {
                            "tbl": [
                                {
                                    "path": source.name,
                                    "size_bytes": source.stat().st_size,
                                    "row_count": 1,
                                    "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                                }
                            ]
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    schemas = {"customer": {"columns": [{"name": "id", "type": "BIGINT"}]}}
    benchmark = SimpleNamespace(
        output_dir=tmp_path, tables={"customer": source, "store_sales": organized}, get_schema=lambda: schemas
    )
    config = BenchmarkConfig(
        name="tpcds",
        display_name="TPC-DS",
        scale_factor=1.0,
        options={"datagen_backend": "legacy", "table_format": "parquet"},
    )
    validator = BenchmarkDataValidator("tpcds")
    validator.table_expectations = {
        table: TableExpectation(table, 1, [f"{table}.dat"]) for table in ("store_sales", "customer")
    }

    source.write_text("2|\n", encoding="utf-8")
    assert not validator.validate_data_directory(tmp_path).valid
    with pytest.raises(RuntimeError, match="content digest"):
        FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    source.write_text("1|\n", encoding="utf-8")
    results = _run_format_conversion(benchmark, config)

    assert results.keys() == {"customer"}
    assert benchmark.tables == {"store_sales": organized, "customer": tmp_path / "customer.parquet"}
    assert pq.read_table(tmp_path / "customer.parquet").to_pydict() == {"id": [1]}
    assert validator.validate_data_directory(tmp_path).valid
    valid, _, presence = _validate_manifest_if_present(benchmark, config)
    assert (valid, presence) == (True, "present")

    customer = tmp_path / "customer.parquet"
    converted = customer.read_bytes()
    customer.write_bytes(converted[:-4] + b"bad!")
    assert not validator.validate_data_directory(tmp_path).valid
    with pytest.raises(RuntimeError, match="content digest"):
        FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", {"customer": {"columns": [{"name": "id", "type": "BIGINT"}]}}
        )
    customer.write_bytes(converted)

    pq.write_table(pa.table({"id": [2]}), organized)
    with pytest.raises(RuntimeError, match="content digest"):
        FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, tmp_path, "parquet", {})

    organized.write_bytes(original[:-4] + b"bad!")
    result = validator.validate_data_directory(tmp_path)
    assert not result.valid
    assert any("digest mismatch" in issue for issue in result.issues)
    valid, _, presence = _validate_manifest_if_present(benchmark, config)
    assert (valid, presence) == (False, "present")

    organized.write_bytes(original)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    shards = []
    for filename in ("customer_1_2.dat", "customer_1_2.dat.gz", "customer_2_2.dat"):
        path = tmp_path / filename
        path.write_bytes(b"1|\n")
        shards.append(
            {"path": filename, "size_bytes": 3, "row_count": 1, "sha256": hashlib.sha256(b"1|\n").hexdigest()}
        )
    manifest["tables"]["customer"] = {"formats": {"tbl": shards}}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    valid, _, presence = _validate_manifest_if_present(benchmark, config)
    assert (valid, presence) == (False, "present")
    shards.pop(1)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert _validate_manifest_if_present(benchmark, config)[0]
    del manifest["tables"]["store_sales"]["formats"]["parquet"][0]["sha256"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    valid, _, presence = _validate_manifest_if_present(benchmark, config)
    assert (valid, presence) == (False, "present")
