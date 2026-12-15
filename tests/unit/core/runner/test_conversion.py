from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats, load_manifest, write_manifest
from benchbox.core.runner import conversion as conv_module
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.utils.format_converters import ConversionOptions, ConversionResult

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _published(root, table):
    manifest = load_manifest(root / "_datagen_manifest.json")
    return root / manifest.tables[table].formats["parquet"][0].path


class _FakeConverter:
    def __init__(self, output_file: Path):
        self._output_file = output_file

    def convert(self, source_files, table_name, schema, options):
        if not self._output_file.exists():
            self._output_file.write_text("dummy", encoding="utf-8")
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
    source_file.write_bytes(b"1|abcdef|\n")
    output_file = tmp_path / "customer.parquet"

    orchestrator = FormatConversionOrchestrator()
    orchestrator._converters = {"parquet": _FakeConverter(output_file)}

    monkeypatch.setattr(conv_module, "load_manifest", lambda _, **kwargs: manifest)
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


def _two_table_conversion(tmp_path):
    manifest = _build_manifest_with_tbl()
    schemas = {name: {"columns": [{"name": "id", "type": "INTEGER"}]} for name in ("first", "last")}
    manifest.tables = {}
    for name in schemas:
        path = tmp_path / f"{name}.tbl"
        path.write_text("1|\n2|\n")
        manifest.tables[name] = TableFormats(
            formats={"tbl": [ConvertedFileEntry(path=path.name, size_bytes=path.stat().st_size, row_count=2)]}
        )
    manifest_path = tmp_path / "_datagen_manifest.json"
    write_manifest(manifest, manifest_path)
    return manifest_path, schemas


@pytest.mark.parametrize("historical_options", [False, True], ids=["physical-options", "historical-options"])
def test_reuses_matching_parquet_without_reading_damaged_delimited_source(tmp_path, historical_options):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    options = ConversionOptions()
    results = orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert set(results) == schemas.keys()
    original = {path: path.stat().st_mtime_ns for result in results.values() for path in result.output_files}
    if historical_options:
        manifest = load_manifest(manifest_path)
        for table in manifest.tables.values():
            table.formats["parquet"][0].conversion_options.pop("physical_options")
        write_manifest(manifest, manifest_path)

    (tmp_path / "last.tbl").write_text("100|\n2|\n")
    if historical_options:
        with pytest.raises(ValueError, match="source size differs"):
            orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    else:
        assert not orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert {path: path.stat().st_mtime_ns for path in original} == original


@pytest.mark.parametrize(
    ("changes", "damage", "message"),
    [
        ({"compression": "gzip"}, "missing", "not a file"),
        ({"row_group_size": 1}, "size", "source size differs"),
        ({"partition_cols": ["id"]}, "duplicate", "duplicate source file"),
        ({"compression": "gzip"}, "hardlink", "duplicate source file"),
        ({"compression": "gzip"}, "cross-table", "duplicate source file"),
        ({"data_page_version": "2.0"}, "size", "source size differs"),
        ({"has_header": True}, "size", "source size differs"),
    ],
)
def test_checks_all_planned_source_entries_before_overwriting_parquet(tmp_path, changes, damage, message):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    options = ConversionOptions()
    results = orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    original = {path: path.read_bytes() for result in results.values() for path in result.output_files}

    source = tmp_path / "last.tbl"
    if damage == "missing":
        source.unlink()
    elif damage == "size":
        source.write_text("100|\n2|\n")
    elif damage == "cross-table":
        source.unlink()
        source.hardlink_to(tmp_path / "first.tbl")
    else:
        manifest = load_manifest(manifest_path)
        entries = manifest.tables["last"].formats["tbl"]
        if damage == "hardlink":
            (tmp_path / "alias.tbl").hardlink_to(source)
            entries.append(replace(entries[0], path="alias.tbl"))
        else:
            entries.append(replace(entries[0], path="nested/../last.tbl"))
            (tmp_path / "nested").mkdir()
        write_manifest(manifest, manifest_path)
    before = manifest_path.read_bytes()

    with pytest.raises(ValueError, match=message):
        orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, replace(options, **changes))

    assert {path: path.read_bytes() for path in original} == original
    assert manifest_path.read_bytes() == before
    assert not (tmp_path / "first").exists()


@pytest.mark.parametrize("format_key", ["parquet", "PARQUET"])
def test_historical_parquet_cannot_be_replaced_from_unverified_raw_bytes(tmp_path, format_key):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    converter = FormatConversionOrchestrator()
    results = converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    manifest = load_manifest(manifest_path)
    last = manifest.tables["last"].formats
    last["parquet"][0].conversion_options.pop("physical_options")
    last[format_key] = last.pop("parquet")
    last["tbl"][0].metadata.pop("sha256")
    write_manifest(manifest, manifest_path)
    (tmp_path / "last.tbl").write_text("9|\n2|\n")
    outputs = [manifest_path, *(path for result in results.values() for path in result.output_files)]
    original = {path: path.read_bytes() for path in outputs}

    options = ConversionOptions(compression="gzip")
    with pytest.raises(ValueError, match="Cannot verify historical source"):
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert {path: path.read_bytes() for path in outputs} == original


@pytest.mark.parametrize("changed_value", ["9", "100"])
def test_runner_preserves_verified_parquet_when_raw_value_changes(tmp_path, changed_value):
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _run_format_conversion
    from benchbox.core.schemas import BenchmarkConfig

    manifest_path, schemas = _two_table_conversion(tmp_path)
    benchmark = SimpleNamespace(output_dir=tmp_path, get_schema=lambda: schemas)
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options={"table_format": "parquet"})
    results = _run_format_conversion(benchmark, config)
    assert results
    outputs = [manifest_path, *(path for result in results.values() for path in result.output_files)]
    original = {path: path.read_bytes() for path in outputs}
    (tmp_path / "last.tbl").write_text(f"{changed_value}|\n2|\n", encoding="utf-8")

    assert _run_format_conversion(benchmark, config) == {}
    config.options["table_format_compression"] = "gzip"
    with pytest.raises(RuntimeError, match="conversion to parquet failed"):
        _run_format_conversion(benchmark, config)
    assert {path: path.read_bytes() for path in outputs} == original


def test_published_parquet_identity_ignores_raw_part_boundaries(tmp_path):
    from benchbox.utils.native_datagen import NATIVE_ORGANIZATION_VERSION

    identities = []
    for count in (1, 2):
        root = tmp_path / str(count)
        root.mkdir()
        manifest_path, schemas = _two_table_conversion(root)
        manifest = load_manifest(manifest_path)
        manifest.extra_fields["data_organization"] = {
            "version": NATIVE_ORGANIZATION_VERSION,
            "format": "parquet",
            "tables": {},
        }
        if count == 2:
            entries = []
            for index in (1, 2):
                path = root / f"last.tbl.{index}"
                path.write_bytes(f"{index}|\n".encode())
                entries.append(ConvertedFileEntry(path=path.name, size_bytes=path.stat().st_size, row_count=1))
            manifest.tables["last"].formats["tbl"] = entries
        write_manifest(manifest, manifest_path)
        FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, root, "parquet", schemas)
        output = load_manifest(manifest_path)
        options = output.tables["last"].formats["parquet"][0].conversion_options
        assert len(options["physical_options"]["sources"]) == count
        identities.append(output.extra_fields["parquet_data_generation_identity_hash"])
    assert identities[0] == identities[1]


@pytest.mark.parametrize("partitioned", [False, True])
def test_generation_never_consumes_flat_sources(tmp_path, partitioned):
    manifest_path, schemas = _partitionable_tables(tmp_path)
    raw = tmp_path / "last.tbl"
    if partitioned:
        destination = tmp_path / "first"
        destination.mkdir()
        raw = raw.rename(destination / raw.name)
        manifest = load_manifest(manifest_path)
        manifest.tables["last"].formats["tbl"][0].path = "first/last.tbl"
        write_manifest(manifest, manifest_path)
    else:
        (tmp_path / "first.parquet").hardlink_to(raw)
    original = raw.read_bytes()
    options = ConversionOptions(partition_cols=["id"] if partitioned else [])
    results = FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", schemas, options
    )
    assert all(result.output_files[0].parent != tmp_path for result in results.values())
    assert raw.read_bytes() == original
    assert not (tmp_path / "last.parquet").exists()


def test_source_checksum_controls_first_conversion_and_later_reuse(tmp_path):
    import hashlib

    import pyarrow.parquet as pq

    manifest_path, schemas = _two_table_conversion(tmp_path)
    manifest = load_manifest(manifest_path)
    raw = tmp_path / "last.tbl"
    manifest.tables["last"].formats["tbl"][0].checksum = hashlib.sha256(raw.read_bytes()).hexdigest()
    write_manifest(manifest, manifest_path)
    converter = FormatConversionOrchestrator()
    raw.write_text("9|\n2|\n")
    with pytest.raises(ValueError, match="source content differs"):
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    assert not (tmp_path / "first.parquet").exists()
    raw.write_text("1|\n2|\n")
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)

    raw.write_text("9|\n2|\n")
    manifest = load_manifest(manifest_path)
    source = manifest.tables["last"].formats["tbl"][0]
    source.checksum = source.metadata["sha256"] = hashlib.sha256(raw.read_bytes()).hexdigest()
    write_manifest(manifest, manifest_path)
    assert set(converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)) == {"last"}
    assert pq.read_table(_published(tmp_path, "last"))["id"].to_pylist() == [9, 2]


def test_replacing_partition_layout_publishes_only_new_rows(tmp_path):
    import pyarrow.parquet as pq

    manifest_path, _ = _two_table_conversion(tmp_path)
    manifest = load_manifest(manifest_path)
    del manifest.tables["first"]
    raw = tmp_path / "last.tbl"
    raw.write_bytes(b"1|7|\n2|7|\n")
    manifest.tables["last"].formats["tbl"][0].size_bytes = raw.stat().st_size
    write_manifest(manifest, manifest_path)
    schemas = {"last": {"columns": [{"name": key, "type": "INTEGER"} for key in ("id", "group_id")]}}
    converter = FormatConversionOrchestrator()
    for column in ("id", "group_id"):
        options = ConversionOptions(partition_cols=[column])
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
        assert not converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert not list(_published(tmp_path, "last").glob("id=*"))
    assert sorted(pq.read_table(_published(tmp_path, "last"))["id"].to_pylist()) == [1, 2]


def test_reuse_uses_validated_source_count_for_unmeasured_legacy_estimates(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    manifest = load_manifest(manifest_path)
    last_raw = tmp_path / "last.tbl"
    last_raw.write_text("1|\n2|\n3|\n", encoding="utf-8")
    manifest.tables["last"].formats["tbl"][0].size_bytes = last_raw.stat().st_size
    manifest.tables["last"].formats["tbl"][0].row_count = 250
    write_manifest(manifest, manifest_path)
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)

    updated = load_manifest(manifest_path)
    parquet_entry = updated.tables["last"].formats["parquet"][0]
    assert parquet_entry.row_count == 3
    assert parquet_entry.metadata["measured_source_row_count"] == 3

    last_raw.unlink()
    assert converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas) == {}


@pytest.mark.parametrize("partitioned", [False, True])
def test_supplied_count_cannot_mask_merged_lines_on_later_reuse(tmp_path, partitioned):
    manifest_path, _ = _two_table_conversion(tmp_path)
    manifest = load_manifest(manifest_path)
    del manifest.tables["last"]
    raw = tmp_path / "first.tbl"
    raw.write_text('1|ok\n2|"open\nclose"\n3|ok\n')
    manifest.tables["first"].formats["tbl"][0].size_bytes = raw.stat().st_size
    write_manifest(manifest, manifest_path)
    schemas = {"first": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "val", "type": "VARCHAR"}]}}
    options = ConversionOptions(expected_row_count=3, partition_cols=["id"] if partitioned else [])
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    with pytest.raises(RuntimeError, match="Conversion failed for table first") as error:
        converter.convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", schemas, replace(options, expected_row_count=None)
        )
    assert "input=4 rows, output=3 rows" in str(error.value.__cause__)


def test_reuse_repairs_stale_inventory_count(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    manifest = load_manifest(manifest_path)
    manifest.tables["last"].formats["parquet"][0].row_count = 99
    write_manifest(manifest, manifest_path)
    assert set(converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)) == {"last"}
    assert load_manifest(manifest_path).tables["last"].formats["parquet"][0].row_count == 2


def test_reuse_refuses_unvalidated_unmeasured_parquet_when_validation_enabled(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", schemas, ConversionOptions(validate_row_count=False)
    )
    (tmp_path / "last.tbl").unlink()
    with pytest.raises(ValueError, match="not a file"):
        converter.convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", schemas, ConversionOptions(validate_row_count=True)
        )


def test_reuse_rejects_measured_manifest_row_count_mismatch(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    manifest = load_manifest(manifest_path)
    manifest.extra_fields["row_counts_source"] = "measured"
    manifest.tables["last"].formats["tbl"][0].row_count = 99
    write_manifest(manifest, manifest_path)
    (tmp_path / "last.tbl").unlink()
    with pytest.raises(ValueError, match="not a file"):
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)


def test_reuse_promotes_parquet_and_checks_digest_without_raw_entries(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    manifest = load_manifest(manifest_path)
    manifest.format_preference = ["tbl", "parquet"]
    write_manifest(manifest, manifest_path)
    assert not converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    manifest = load_manifest(manifest_path)
    assert manifest.format_preference == ["parquet", "tbl"]
    del manifest.tables["last"].formats["tbl"]
    write_manifest(manifest, manifest_path)
    target = _published(tmp_path, "last")
    original = target.read_bytes()
    target.write_bytes(original[:20] + bytes([original[20] ^ 1]) + original[21:])
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)


def _mixed_dialect_inventory(root, *, compressed):
    import gzip

    manifest_path, _ = _two_table_conversion(root)
    manifest = load_manifest(manifest_path)
    del manifest.tables["first"]
    manifest.extra_fields.update(
        csv_delimiter="|",
        csv_has_header=True,
        csv_null_marker="MISSING",
    )
    entries = []
    for directory, content, metadata in (
        ("shard-1", b"id|val\n1|MISSING\n", {}),
        ("shard-2", b"2;b,x\n", {"csv_delimiter": ";", "csv_has_header": False}),
    ):
        path = root / directory / ("shard.csv.gz" if compressed else "shard.csv")
        path.parent.mkdir()
        path.write_bytes(gzip.compress(content) if compressed else content)
        entries.append(
            ConvertedFileEntry(
                path=str(path.relative_to(root)),
                size_bytes=path.stat().st_size,
                row_count=1,
                metadata=metadata,
            )
        )
    manifest.tables["last"] = TableFormats(formats={"csv": entries})
    write_manifest(manifest, manifest_path)
    schemas = {"last": {"columns": [{"name": key, "type": "VARCHAR"} for key in ("id", "val")]}}
    return manifest_path, schemas


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize("partitioned", [False, True], ids=["single-file", "partitioned"])
def test_repeated_conversion_preserves_per_shard_dialect_and_identity(tmp_path, compressed, partitioned):
    import pyarrow.parquet as pq

    from benchbox.utils.native_datagen import NATIVE_ORGANIZATION_VERSION

    manifest_path, schemas = _mixed_dialect_inventory(tmp_path, compressed=compressed)
    manifest = load_manifest(manifest_path)
    manifest.extra_fields["data_organization"] = {
        "version": NATIVE_ORGANIZATION_VERSION,
        "format": "parquet",
        "tables": {},
    }
    write_manifest(manifest, manifest_path)
    converter = FormatConversionOrchestrator()
    options = ConversionOptions(partition_cols=["val"] if partitioned else [])

    assert converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    first = _published(tmp_path, "last")
    first_rows = [{"id": "1", "val": None}, {"id": "2", "val": "b,x"}]
    assert sorted(pq.read_table(first).to_pylist(), key=lambda row: row["id"]) == first_rows

    manifest = load_manifest(manifest_path)
    old_identity = manifest.extra_fields["parquet_data_generation_identity_hash"]
    manifest.tables["last"].formats["csv"][1].metadata["csv_delimiter"] = ","
    write_manifest(manifest, manifest_path)

    assert converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    second = _published(tmp_path, "last")
    assert sorted(pq.read_table(second).to_pylist(), key=lambda row: row["id"]) == [
        {"id": "1", "val": None},
        {"id": "2;b", "val": "x"},
    ]
    assert sorted(pq.read_table(first).to_pylist(), key=lambda row: row["id"]) == first_rows
    assert load_manifest(manifest_path).extra_fields["parquet_data_generation_identity_hash"] != old_identity
    assert converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options) == {}
    assert _published(tmp_path, "last") == second


def test_delta_conversion_preserves_same_basename_shard_dialects(tmp_path):
    deltalake = pytest.importorskip("deltalake")

    manifest_path, schemas = _mixed_dialect_inventory(tmp_path, compressed=True)
    result = FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, tmp_path, "delta", schemas)
    rows = deltalake.DeltaTable(result["last"].output_files[0]).to_pyarrow_table().to_pylist()
    assert sorted(rows, key=lambda row: row["id"]) == [{"id": "1", "val": None}, {"id": "2", "val": "b,x"}]


def test_conversion_resolves_header_override_by_full_source_path(tmp_path):
    import pyarrow.parquet as pq

    manifest_path, schemas = _mixed_dialect_inventory(tmp_path, compressed=False)
    options = ConversionOptions(has_header=False, file_headers={"shard-1/shard.csv": True})
    converter = FormatConversionOrchestrator()
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert pq.read_table(_published(tmp_path, "last")).to_pylist() == [
        {"id": "1", "val": None},
        {"id": "2", "val": "b,x"},
    ]


@pytest.mark.parametrize(
    ("metadata", "headers", "message"),
    [
        ({"csv_delimiter": "::"}, {}, "delimiter must be a single ASCII CSV character"),
        ({"csv_encoding": "utf-16"}, {}, "Unsupported CSV dialect"),
        ({}, {"shard.csv": True}, "Ambiguous CSV header override"),
    ],
)
def test_refuses_unsupported_dialect_before_creating_outputs(tmp_path, metadata, headers, message):
    manifest_path, schemas = _mixed_dialect_inventory(tmp_path, compressed=False)
    manifest = load_manifest(manifest_path)
    manifest.tables["last"].formats["csv"][1].metadata.update(metadata)
    write_manifest(manifest, manifest_path)
    original = manifest_path.read_bytes()

    converter = FormatConversionOrchestrator()
    output_dir = tmp_path / "conversion"
    with pytest.raises(ValueError, match=message):
        converter.convert_benchmark_tables(
            manifest_path,
            tmp_path,
            "parquet",
            schemas,
            ConversionOptions(output_dir=output_dir, file_headers=headers),
        )

    assert not output_dir.exists()
    assert manifest_path.read_bytes() == original


@pytest.mark.parametrize("partitioned", [False, True], ids=["single-file", "partitioned"])
def test_measured_shard_counts_prevent_offsetting_header_errors(tmp_path, partitioned):
    manifest_path, _ = _two_table_conversion(tmp_path)
    manifest = load_manifest(manifest_path)
    del manifest.tables["first"]
    entries = []
    for i, (payload, delimiter, header, rows) in enumerate(
        [(b"a,b\nx,y\n", ",", False, 1), (b"r;s\nt;u\n", ";", True, 2)], start=1
    ):
        path = tmp_path / f"shard-{i}.csv"
        path.write_bytes(payload)
        entries.append(
            ConvertedFileEntry(
                path=path.name,
                size_bytes=path.stat().st_size,
                row_count=rows,
                metadata={"csv_delimiter": delimiter, "csv_has_header": header},
            )
        )
    manifest.tables["last"] = TableFormats(formats={"csv": entries})
    write_manifest(manifest, manifest_path)
    schema = {"last": {"columns": [{"name": key, "type": "VARCHAR"} for key in ("a", "b")]}}
    options = ConversionOptions(partition_cols=["a"] if partitioned else [])
    converter = FormatConversionOrchestrator()

    assert (
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schema, options)["last"].row_count == 3
    )
    manifest = load_manifest(manifest_path)
    manifest.extra_fields["row_counts_source"] = "measured"
    write_manifest(manifest, manifest_path)
    original = manifest_path.read_bytes()

    with pytest.raises(RuntimeError, match="Conversion failed for table last") as error:
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schema, options)

    assert "manifest=1 rows, decoded=2 rows" in str(error.value.__cause__)
    assert manifest_path.read_bytes() == original


def test_native_regeneration_refuses_mixed_shard_dialects_before_writing(tmp_path):
    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError

    manifest_path, schemas = _mixed_dialect_inventory(tmp_path, compressed=True)
    manifest = load_manifest(manifest_path)
    manifest.extra_fields["generator_backend"] = NATIVE_BACKEND_NAME
    write_manifest(manifest, manifest_path)
    output_dir = tmp_path / "conversion"

    with pytest.raises(DatagenBackendError, match="does not support mixed CSV dialects"):
        FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path,
            tmp_path,
            "parquet",
            schemas,
            ConversionOptions(output_dir=output_dir),
        )
    assert not output_dir.exists()


def test_unknown_historical_delimiter_requires_reconversion(tmp_path):
    import pyarrow.parquet as pq

    path = tmp_path / "customer.tbl"
    path.write_bytes(b"a;b,c\n")
    manifest = _build_manifest_with_tbl()
    entries = manifest.tables["customer"].formats["tbl"]
    entries[0] = replace(entries[0], size_bytes=path.stat().st_size)
    manifest_path = tmp_path / "_datagen_manifest.json"
    write_manifest(manifest, manifest_path)
    schemas = {"customer": {"columns": [{"name": key, "type": "VARCHAR"} for key in ("a", "b")]}}
    converter = FormatConversionOrchestrator()
    for delimiter, expected in [(";", "a"), (",", "a;b")]:
        options = ConversionOptions(delimiter=delimiter, has_header=False)
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
        assert pq.read_table(_published(tmp_path, "customer"))["a"].to_pylist() == [expected]
        if delimiter == ";":
            manifest = load_manifest(manifest_path)
            manifest.tables["customer"].formats["parquet"][0].conversion_options.pop("physical_options")
            write_manifest(manifest, manifest_path)


def test_reuse_requires_ordered_schema_and_types(tmp_path):
    import pyarrow.parquet as pq

    raw = tmp_path / "customer.tbl"
    raw.write_bytes(b"1|2|\n")
    manifest = _build_manifest_with_tbl()
    entries = manifest.tables["customer"].formats["tbl"]
    entries[0] = replace(entries[0], size_bytes=raw.stat().st_size)
    manifest_path = tmp_path / "_datagen_manifest.json"
    write_manifest(manifest, manifest_path)
    converter = FormatConversionOrchestrator()
    a = {"name": "a", "type": "INTEGER"}
    b = {"name": "b", "type": "INTEGER"}
    for columns, expected in [
        ([a, b], {"a": 1, "b": 2}),
        ([b, a], {"b": 1, "a": 2}),
        ([b, {**a, "type": "VARCHAR"}], {"b": 1, "a": "2"}),
    ]:
        schemas = {"customer": {"columns": columns}}
        converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
        table = pq.read_table(_published(tmp_path, "customer"))
        assert table.column_names == list(expected)
        assert table.to_pylist() == [expected]
        assert not converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)


def test_reconverts_when_parquet_settings_change_and_sources_are_valid(tmp_path):
    import pyarrow.parquet as pq

    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, ConversionOptions())
    options = ConversionOptions(compression="gzip", row_group_size=1)
    results = orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)

    assert set(results) == schemas.keys()
    for result in results.values():
        metadata = pq.read_metadata(result.output_files[0])
        assert metadata.num_row_groups == 2
        assert metadata.row_group(0).column(0).compression == "GZIP"


@pytest.mark.parametrize("corruption", ["footer", "page"])
def test_rejects_corrupt_matching_parquet_and_invalid_reconversion_source(tmp_path, corruption):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    options = ConversionOptions()
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)

    target = _published(tmp_path, "last")
    original = target.read_bytes()
    if corruption == "footer":
        target.write_bytes(original[:-4] + b"BAD!")
    else:
        target.write_bytes(original[:20] + bytes([original[20] ^ 1]) + original[21:])
    source = tmp_path / "last.tbl"
    source.unlink()
    with pytest.raises(ValueError, match="not a file"):
        orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)

    source.write_text("1|\n2|\n")
    results = orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert set(results) == {"last"}
    assert _published(tmp_path, "last").read_bytes() == original
    assert target.read_bytes() != original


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
    monkeypatch.setattr(conv_module, "load_manifest", lambda _, **kwargs: manifest)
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
    monkeypatch.setattr(conv_module, "load_manifest", lambda _, **kwargs: manifest)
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


def test_leaves_unowned_existing_parquet_absent_from_manifest_untouched(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    unowned = tmp_path / "first.parquet"
    unowned.write_bytes(b"unowned-parquet-payload")

    orchestrator = FormatConversionOrchestrator()
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, ConversionOptions())
    assert _published(tmp_path, "first") != unowned

    assert unowned.read_bytes() == b"unowned-parquet-payload"


def test_snapshot_isolates_conversion_from_source_mutation_after_preflight(monkeypatch, tmp_path):
    import hashlib

    import pyarrow.parquet as pq

    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, ConversionOptions())

    source = tmp_path / "last.tbl"
    original_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    real_convert = orchestrator._get_converter("parquet").convert

    def _mutate_during_first_table(source_files, table_name, schema, options, **kwargs):
        if table_name == "first":
            source.write_text("9|\n8|\n", encoding="utf-8")
        return real_convert(source_files, table_name, schema, options, **kwargs)

    monkeypatch.setattr(orchestrator._get_converter("parquet"), "convert", _mutate_during_first_table)
    orchestrator.convert_benchmark_tables(
        manifest_path,
        tmp_path,
        "parquet",
        schemas,
        ConversionOptions(compression="gzip"),
    )

    assert pq.read_table(_published(tmp_path, "last"))["id"].to_pylist() == [1, 2]
    updated = load_manifest(manifest_path)
    assert updated.tables["last"].formats["tbl"][0].metadata["sha256"] == original_digest


@pytest.mark.parametrize("partitioned", [False, True])
def test_pinned_reader_keeps_old_generation_across_commit(monkeypatch, tmp_path, partitioned):
    import pyarrow.parquet as pq

    manifest_path, schemas = _partitionable_tables(tmp_path)
    converter = FormatConversionOrchestrator()
    options = ConversionOptions(partition_cols=["id"] if partitioned else [])
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    pinned = converter.committed_manifest
    paths = {name: tmp_path / pinned["tables"][name]["formats"]["parquet"][0]["path"] for name in schemas}
    first = pq.read_table(paths["first"])
    original_manifest = manifest_path.read_bytes()
    commit = conv_module.write_manifest

    def observe_before_commit(manifest, path):
        assert path.read_bytes() == original_manifest
        for name, old in paths.items():
            assert _published(tmp_path, name) == old
            assert old != tmp_path / manifest.tables[name].formats["parquet"][0].path
        commit(manifest, path)

    monkeypatch.setattr(conv_module, "write_manifest", observe_before_commit)
    converter.convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", schemas, replace(options, compression="gzip")
    )
    assert pq.read_table(paths["last"]).equals(first)
    assert all(_published(tmp_path, name) != old for name, old in paths.items())
    assert converter.committed_manifest != pinned


def test_decode_corrupt_payload_before_publishing(monkeypatch, tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    manifest, schemas = _two_table_conversion(tmp_path)
    original = manifest.read_bytes()
    converter = FormatConversionOrchestrator()
    writer = converter._get_converter("parquet")
    convert = writer.convert

    def corrupt(**kwargs):
        result = convert(**kwargs)
        path = result.output_files[0]
        payload = path.read_bytes()
        path.write_bytes(payload[:4] + bytes([255]) * 12 + payload[16:])
        assert pq.read_metadata(path).num_rows == 2
        return result

    monkeypatch.setattr(writer, "convert", corrupt)
    with pytest.raises((OSError, pa.ArrowInvalid)):
        converter.convert_benchmark_tables(manifest, tmp_path, "parquet", schemas)
    assert manifest.read_bytes() == original


@pytest.mark.parametrize("start_partitioned", [False, True])
def test_round_trip_between_managed_layouts(tmp_path, start_partitioned):
    manifest_path, schemas = _partitionable_tables(tmp_path)
    converter = FormatConversionOrchestrator()
    for partitioned in (start_partitioned, not start_partitioned, start_partitioned):
        options = ConversionOptions(partition_cols=["id"] if partitioned else [])
        results = converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
        assert set(results) == schemas.keys()
        assert load_manifest(manifest_path).tables["first"].formats["parquet"][0].is_directory == partitioned
        assert _published(tmp_path, "first") == results["first"].output_files[0]
        assert not converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)


@pytest.mark.parametrize("partitioned", [False, True])
def test_retry_interrupted_first_publish_without_source_hash(tmp_path, partitioned):
    manifest, schemas = _partitionable_tables(tmp_path)
    raw = manifest.read_bytes()
    options = ConversionOptions(partition_cols=["id"] if partitioned else [])
    convert = FormatConversionOrchestrator().convert_benchmark_tables
    convert(manifest, tmp_path, "parquet", schemas, options)
    manifest.write_bytes(raw)
    assert convert(manifest, tmp_path, "parquet", schemas, options).keys() == schemas.keys()
    assert convert(manifest, tmp_path, "parquet", schemas, options) == {}


def test_reuse_rejects_aliases_without_raw_shards(tmp_path):
    manifest, schemas = _two_table_conversion(tmp_path)
    convert = FormatConversionOrchestrator().convert_benchmark_tables
    convert(manifest, tmp_path, "parquet", schemas)
    for path in tmp_path.glob("*.tbl"):
        path.unlink()
    last = _published(tmp_path, "last")
    last.unlink()
    last.hardlink_to(_published(tmp_path, "first"))
    with pytest.raises(ValueError, match="aliases another file"):
        convert(manifest, tmp_path, "parquet", schemas)


def test_manifest_lock_spans_load_and_commit_through_symlink(tmp_path, monkeypatch):
    from benchbox.utils.host_lock import try_lock, unlock

    manifest, schemas = _two_table_conversion(tmp_path)
    alias = tmp_path / "alias.json"
    alias.symlink_to(manifest)
    lock = tmp_path / f".{manifest.name}.conversion.lock"
    observed = []

    def check_lock(operation):
        def wrapped(*args, **kwargs):
            with lock.open("a+b") as other:
                acquired = try_lock(other.fileno())
                if acquired:
                    unlock(other.fileno())
                observed.append(acquired)
            return operation(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(conv_module, "load_manifest", check_lock(load_manifest))
    monkeypatch.setattr(conv_module, "write_manifest", check_lock(write_manifest))
    FormatConversionOrchestrator().convert_benchmark_tables(alias, tmp_path, "parquet", schemas)
    assert observed == [False, False]
    assert alias.is_symlink()
    assert load_manifest(manifest).format_preference[0] == "parquet"


def test_conversion_refuses_a_newer_generation_after_runner_selection(tmp_path):
    import json
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _run_format_conversion
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.utils.table_inventory import ManifestPaths, table_inventory

    path, schemas = _two_table_conversion(tmp_path)
    original = json.loads(path.read_bytes())
    tables = ManifestPaths({name: table_inventory(tmp_path, original, name) for name in schemas}, manifest=original)
    benchmark = SimpleNamespace(output_dir=tmp_path, get_schema=lambda: schemas, tables=tables)
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options={"table_format": "parquet"})
    FormatConversionOrchestrator().convert_benchmark_tables(path, tmp_path, "parquet", schemas)
    committed = path.read_bytes()
    with pytest.raises(RuntimeError, match="conversion to parquet failed") as error:
        _run_format_conversion(benchmark, config)
    assert "Dataset changed after selection" in str(error.value.__cause__)
    assert path.read_bytes() == committed
    assert benchmark.tables is tables


def test_parquet_only_rejects_cross_table_alias(tmp_path):
    manifest, schemas = _two_table_conversion(tmp_path)
    convert = FormatConversionOrchestrator().convert_benchmark_tables
    convert(manifest, tmp_path, "parquet", schemas)
    snapshot = load_manifest(manifest)
    for table in snapshot.tables.values():
        del table.formats["tbl"]
    snapshot.tables["last"].formats["parquet"] = snapshot.tables["first"].formats["parquet"]
    write_manifest(snapshot, manifest)
    with pytest.raises(ValueError, match="Overlapping Parquet"):
        convert(manifest, tmp_path, "parquet", schemas)


def test_retry_partition_install_interrupted_before_manifest_commit(tmp_path):
    manifest_path, schemas = _partitionable_tables(tmp_path)
    converter = FormatConversionOrchestrator()
    options = ConversionOptions(partition_cols=["id"])
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    before = manifest_path.read_bytes()
    changed = replace(options, compression="gzip")
    converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, changed)
    manifest_path.write_bytes(before)
    assert (
        set(converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, changed)) == schemas.keys()
    )
    assert not converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, changed)


def test_parquet_batch_rolls_back_all_outputs_when_manifest_write_fails(monkeypatch, tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, ConversionOptions())

    original_first = _published(tmp_path, "first").read_bytes()
    original_last = _published(tmp_path, "last").read_bytes()
    original_manifest = manifest_path.read_text(encoding="utf-8")

    def _fail_write_manifest(*_args, **_kwargs):
        raise OSError("simulated manifest write failure")

    monkeypatch.setattr(conv_module, "write_manifest", _fail_write_manifest)
    with pytest.raises(OSError, match="simulated manifest write failure"):
        orchestrator.convert_benchmark_tables(
            manifest_path,
            tmp_path,
            "parquet",
            schemas,
            ConversionOptions(compression="gzip"),
        )

    assert _published(tmp_path, "first").read_bytes() == original_first
    assert _published(tmp_path, "last").read_bytes() == original_last
    assert manifest_path.read_text(encoding="utf-8") == original_manifest


def _partitionable_tables(tmp_path):
    schemas = {
        name: {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "val", "type": "VARCHAR"}]}
        for name in ("first", "last")
    }
    manifest = _build_manifest_with_tbl()
    manifest.tables = {}
    for name in schemas:
        path = tmp_path / f"{name}.tbl"
        path.write_text("1|a|\n2|b|\n", encoding="utf-8")
        manifest.tables[name] = TableFormats(
            formats={"tbl": [ConvertedFileEntry(path=path.name, size_bytes=path.stat().st_size, row_count=2)]}
        )
    manifest_path = tmp_path / "_datagen_manifest.json"
    write_manifest(manifest, manifest_path)
    return manifest_path, schemas


@pytest.mark.parametrize("failure_stage", ["convert", "publish"])
def test_partitioned_batch_failure_is_retryable_after_repair(monkeypatch, tmp_path, failure_stage):
    import pyarrow.parquet as pq

    import benchbox.utils.format_converters.parquet_converter as parquet_converter_module

    manifest_path, schemas = _partitionable_tables(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    options = ConversionOptions(partition_cols=["id"])
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)

    original_manifest = manifest_path.read_text(encoding="utf-8")
    next_options = ConversionOptions(partition_cols=["val"], compression="gzip")

    if failure_stage == "convert":
        (tmp_path / "last.tbl").write_text("bad|a|\n2|b|\n", encoding="utf-8")
        manifest = load_manifest(manifest_path)
        manifest.tables["last"].formats["tbl"][0].size_bytes = (tmp_path / "last.tbl").stat().st_size
        manifest.tables["last"].formats["tbl"][0].metadata["sha256"] = conv_module.sha256_file(tmp_path / "last.tbl")
        write_manifest(manifest, manifest_path)
        with pytest.raises(RuntimeError, match="Conversion failed for table last"):
            orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, next_options)
        (tmp_path / "last.tbl").write_text("1|a|\n2|b|\n", encoding="utf-8")
        manifest_path.write_text(original_manifest, encoding="utf-8")
    else:
        real_rename = parquet_converter_module._rename_path

        def _fail_second_table_publish(source: Path, target: Path) -> None:
            if target.name == "last":
                raise OSError("injected second-table publish failure")
            real_rename(source, target)

        monkeypatch.setattr(parquet_converter_module, "_rename_path", _fail_second_table_publish)
        with pytest.raises(RuntimeError, match="Conversion failed for table last") as error:
            orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, next_options)
        assert "injected second-table publish failure" in str(error.value.__cause__)
        monkeypatch.setattr(parquet_converter_module, "_rename_path", real_rename)

    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    assert {file.parent.name for file in _published(tmp_path, "first").rglob("*.parquet")} == {"id=1", "id=2"}
    assert sorted(pq.read_table(_published(tmp_path, "first"))["id"].to_pylist()) == [1, 2]
    assert sorted(pq.read_table(_published(tmp_path, "last"))["id"].to_pylist()) == [1, 2]

    retried = orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, next_options)
    assert set(retried) == {"first", "last"}
    for name in schemas:
        assert {file.parent.name for file in _published(tmp_path, name).rglob("*.parquet")} == {"val=a", "val=b"}


def test_external_output_dir_records_resolvable_path_and_preserves_unowned(tmp_path):
    import pyarrow.parquet as pq

    input_dir = tmp_path / "input"
    external_dir = tmp_path / "external"
    input_dir.mkdir()
    external_dir.mkdir()
    manifest_path, schemas = _two_table_conversion(input_dir)
    orchestrator = FormatConversionOrchestrator()

    stale_in_input = input_dir / "first.parquet"
    stale_in_input.write_bytes(b"stale-input-copy")

    options = ConversionOptions(output_dir=external_dir)
    orchestrator.convert_benchmark_tables(manifest_path, input_dir, "parquet", schemas, options)

    manifest = load_manifest(manifest_path)
    recorded_entry = manifest.tables["first"].formats["parquet"][0]
    resolved_from_manifest = (input_dir / recorded_entry.path).resolve()
    assert resolved_from_manifest.is_relative_to(external_dir.resolve())
    assert stale_in_input.read_bytes() == b"stale-input-copy"
    assert pq.read_table(resolved_from_manifest)["id"].to_pylist() == [1, 2]
    assert orchestrator.convert_benchmark_tables(manifest_path, input_dir, "parquet", schemas, options) == {}

    other_external = tmp_path / "other_external"
    other_external.mkdir()
    unowned = other_external / "first.parquet"
    unowned.write_bytes(b"foreign-parquet")
    orchestrator.convert_benchmark_tables(
        manifest_path, input_dir, "parquet", schemas, ConversionOptions(output_dir=other_external)
    )
    assert _published(input_dir, "first").is_relative_to(other_external.resolve())
    assert unowned.read_bytes() == b"foreign-parquet"


def test_rejects_same_size_foreign_file_replacing_partition_receipt_on_reuse(tmp_path):
    raw = tmp_path / "first.tbl"
    raw.write_bytes(b"1|a|\n2|b|\n")
    manifest = ManifestV2(
        benchmark="tpch",
        scale_factor=0.01,
        tables={
            "first": TableFormats(
                formats={"tbl": [ConvertedFileEntry(path="first.tbl", size_bytes=raw.stat().st_size, row_count=2)]}
            )
        },
        format_preference=["tbl"],
    )
    manifest_path = tmp_path / "_datagen_manifest.json"
    write_manifest(manifest, manifest_path)
    schemas = {
        "first": {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "val", "type": "VARCHAR"},
            ]
        }
    }
    orchestrator = FormatConversionOrchestrator()
    options = ConversionOptions(partition_cols=["id"])
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)

    original = manifest_path.read_bytes()
    missing_map = load_manifest(manifest_path)
    del missing_map.tables["first"].formats["tbl"]
    del missing_map.tables["first"].formats["parquet"][0].metadata["parquet_sha256"]
    write_manifest(missing_map, manifest_path)
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas)
    manifest_path.write_bytes(original)

    old = _published(tmp_path, "first")
    receipt = old / "_benchbox_parquet_checksums.json"
    receipt_size = receipt.stat().st_size
    receipt.unlink()
    (old / "foreign.csv").write_bytes(b"x" * receipt_size)
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert (old / "foreign.csv").read_bytes() == b"x" * receipt_size
    assert _published(tmp_path, "first") != old


def test_check_same_format_rejects_missing_physical_checksum_and_partition_foreign_file(tmp_path):
    manifest_path, schemas = _two_table_conversion(tmp_path)
    orchestrator = FormatConversionOrchestrator()
    orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, ConversionOptions())

    manifest = load_manifest(manifest_path)
    del manifest.tables["last"].formats["tbl"]
    manifest.tables["last"].formats["parquet"][0].metadata.pop("parquet_sha256")
    write_manifest(manifest, manifest_path)

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, ConversionOptions())


def test_published_layout_normalizes_uniform_header_overrides_and_distinguishes_mixed():
    base_meta = {"row_group_size": 100, "compression": "snappy", "parquet_writer": "pyarrow"}
    uniform_single = ConvertedFileEntry(
        path="t.parquet",
        size_bytes=10,
        row_count=2,
        metadata=base_meta,
        conversion_options={
            "physical_options": {
                "sources": [["t.tbl", 10, 2, "a", None]],
                "has_header": False,
                "file_headers": {"t.tbl": False},
            }
        },
    )
    uniform_two = ConvertedFileEntry(
        path="t.parquet",
        size_bytes=10,
        row_count=2,
        metadata=base_meta,
        conversion_options={
            "physical_options": {
                "sources": [["t.tbl.1", 5, 1, "a", None], ["t.tbl.2", 5, 1, "b", None]],
                "has_header": False,
                "file_headers": {},
            }
        },
    )
    mixed_first = ConvertedFileEntry(
        path="t.parquet",
        size_bytes=10,
        row_count=2,
        metadata=base_meta,
        conversion_options={
            "physical_options": {
                "sources": [["t.tbl.1", 5, 1, "a", None], ["t.tbl.2", 5, 1, "b", None]],
                "has_header": False,
                "file_headers": {"t.tbl.1": True},
            }
        },
    )
    mixed_second = ConvertedFileEntry(
        path="t.parquet",
        size_bytes=10,
        row_count=2,
        metadata=base_meta,
        conversion_options={
            "physical_options": {
                "sources": [["t.tbl.1", 5, 1, "a", None], ["t.tbl.2", 5, 1, "b", None]],
                "has_header": False,
                "file_headers": {"t.tbl.2": True},
            }
        },
    )
    assert conv_module._published_layout(uniform_single) == conv_module._published_layout(uniform_two)
    assert conv_module._published_layout(mixed_first) != conv_module._published_layout(mixed_second)
    assert conv_module._published_layout(mixed_first) != conv_module._published_layout(uniform_two)
