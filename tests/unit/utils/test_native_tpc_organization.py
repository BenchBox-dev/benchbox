from __future__ import annotations

import gzip
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.native_organization import generate_native_organized_parquet
from benchbox.core.read_primitives.generator import ReadPrimitivesDataGenerator
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _check_table_directory_collisions, _manifest_identity_matches
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_version import PARQUET_WRITER, manifest_datagen_is_current
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import (
    ORGANIZED_PARQUET_WRITER,
    NativeLibraryRequest,
    bind_datagen_backend,
    read_parquet_writer,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROWS = ["2|A|second|", "1|B|first|", "3|B||", "2|A|second|"]


def _install_input(monkeypatch, table, extra_table=None, *, rows=ROWS, wrong_extra_table=False, complete=False):
    writes = []

    def write_tables(benchmark, scale, output_dir, **kwargs):
        writes.append(benchmark)
        inputs = {table: rows}
        if complete:
            inputs.update({name: ["7|"] for name in TPCHDataGenerator._build_schema_registry() if name != table})
        if extra_table is not None:
            inputs[extra_table] = ["7|", "8|", "7|", "9|"]
        stats = []
        for name, table_rows in inputs.items():
            if kwargs.get("tables") is not None and name not in kwargs["tables"]:
                continue
            if kwargs["format"] == "parquet":
                path = output_dir / f"{name}.parquet"
                keys, names, comments = zip(*(row[:-1].split("|") for row in table_rows), strict=True)
                pq.write_table(
                    pa.table({"r_regionkey": [int(key) for key in keys], "r_name": names, "r_comment": comments}), path
                )
            else:
                path = output_dir / f"{name}.tbl"
                path.write_bytes(("\n".join(table_rows) + "\n").encode())
            reported = "unexpected" if wrong_extra_table and name == extra_table else name
            stats.append(SimpleNamespace(table=reported, path=path, rows=len(table_rows), bytes=path.stat().st_size))
        return stats

    monkeypatch.setattr(
        "benchbox.utils.native_datagen.load_benchbox_datagen",
        lambda: SimpleNamespace(__version__="0.3.0", write_tables=write_tables),
    )
    return writes


@pytest.mark.parametrize("extra_table", [None, "nation"], ids=["missing", "wrong"])
def test_split_native_generation_requires_the_complete_delimited_selection(tmp_path, monkeypatch, extra_table):
    writes = _install_input(monkeypatch, "region", extra_table, wrong_extra_table=True)
    config = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey")]})
    registry = TPCHDataGenerator._build_schema_registry()
    schemas = {name: registry[name] for name in ("region", "nation")}
    with pytest.raises(DatagenBackendError, match="Expected native delimited tables"):
        generate_native_organized_parquet(NativeLibraryRequest("tpch", 0.01), tmp_path, config, schemas)
    assert writes == ["tpch", "tpch"]
    assert not (tmp_path / "region.parquet").exists()


@pytest.mark.parametrize(
    ("generator_type", "table", "key", "group"),
    [
        (TPCHDataGenerator, "region", "r_regionkey", "r_name"),
        (TPCDSDataGenerator, "reason", "r_reason_sk", "r_reason_id"),
    ],
)
def test_native_organization_preserves_rows_and_reuses_effective_layout(
    tmp_path, monkeypatch, generator_type, table, key, group
):
    untreated = "nation" if table == "region" else "income_band"
    writes = _install_input(monkeypatch, table, untreated)

    def generator_for(config):
        generator = generator_type(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
        generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
        generator.validator.table_expectations.clear()
        return generator

    def generate(config):
        paths = generator_for(config).generate()[table]
        return paths[0] if isinstance(paths, list) else paths

    manifest_path = tmp_path / "_datagen_manifest.json"
    raw = generate(None)
    assert raw.read_text(encoding="utf-8").splitlines() == ROWS

    config = DataOrganizationConfig(
        table_configs={table: [SortColumn(key, SortOrder.DESC)]},
        table_partition_configs={table: [group]},
        compression="none",
        row_group_size=2,
    )
    organized = generate(config.to_dict())
    first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    result = pq.read_table(organized)
    assert first_manifest["parquet_data_generation_identity_hash"] != first_manifest["data_generation_identity_hash"]
    assert result.column(key).to_pylist() == [2, 2, 3, 1]
    assert result.column(group).to_pylist() == ["A", "A", "B", "B"]
    assert result.column(2).to_pylist() == ["second", "second", None, "first"]
    assert pq.read_metadata(organized).num_row_groups == 2
    assert raw.read_text(encoding="utf-8").splitlines() == ROWS
    assert first_manifest["generator_backend"] == "benchbox-datagen"
    assert first_manifest["generator_backend_version"] == "0.3.0"

    config.table_clustering_methods["irrelevant"] = "hilbert"
    assert generate(config) == organized
    assert len(writes) == 2
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == first_manifest

    raw_bytes = {path: path.read_bytes() for path in (raw, raw.with_name(untreated + raw.suffix))}
    converter = FormatConversionOrchestrator()
    schemas = {untreated: {"name": untreated, "columns": [{"name": "key", "type": "INTEGER"}]}}
    options = ConversionOptions(compression="gzip", row_group_size=3, validate_row_count=True)
    converted = converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    converted_path = converted[untreated].output_files[0]
    assert Counter(pq.read_table(converted_path).column("key").to_pylist()) == Counter([7, 8, 7, 9])
    assert table not in converted
    assert pq.read_table(organized).equals(result)
    assert len(writes) == 2
    mixed_bytes = manifest_path.read_bytes()
    mixed = json.loads(mixed_bytes)
    assert mixed["data_generation_identity_hash"] == first_manifest["data_generation_identity_hash"]
    assert mixed["parquet_data_generation_identity_hash"] != first_manifest["parquet_data_generation_identity_hash"]
    assert mixed["parquet_writer"] == "+".join(sorted([ORGANIZED_PARQUET_WRITER, PARQUET_WRITER]))
    assert "parquet_row_group_size" not in mixed
    assert manifest_datagen_is_current(mixed, expected_backend="native", expected_table_format="parquet")
    for name, path, writer, group_size, codec in [
        (table, organized, ORGANIZED_PARQUET_WRITER, 2, "UNCOMPRESSED"),
        (untreated, converted_path, PARQUET_WRITER, 3, "GZIP"),
    ]:
        entry = mixed["tables"][name]["formats"]["parquet"][0]
        footer = pq.read_metadata(path)
        recorded = mixed["parquet_table_layouts"][name]
        assert recorded["writer"] == entry["metadata"]["parquet_writer"] == read_parquet_writer(path) == writer
        assert recorded["row_group_size"] == entry["metadata"]["row_group_size"] == footer.row_group(0).num_rows
        assert entry["metadata"]["row_groups"] == footer.num_row_groups
        assert footer.row_group(0).num_rows == group_size
        recorded_codec = recorded["compression"]
        assert recorded_codec == entry["metadata"]["compression"]
        assert ("UNCOMPRESSED" if recorded_codec == "none" else recorded_codec.upper()) == codec
        assert footer.row_group(0).column(0).compression == codec

    mtimes = {path: path.stat().st_mtime_ns for path in (organized, converted_path)}
    assert not converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    assert {path: path.stat().st_mtime_ns for path in mtimes} == mtimes
    assert manifest_path.read_bytes() == mixed_bytes
    assert {path: path.read_bytes() for path in raw_bytes} == raw_bytes

    changed = ConversionOptions(compression="snappy", row_group_size=2)
    assert set(converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, changed)) == {untreated}
    updated = json.loads(manifest_path.read_bytes())
    assert updated["parquet_row_group_size"] == 2
    assert updated["parquet_data_generation_identity_hash"] != mixed["parquet_data_generation_identity_hash"]
    assert organized.stat().st_mtime_ns == mtimes[organized]
    assert {path: path.read_bytes() for path in raw_bytes} == raw_bytes

    config.table_cluster_configs[table] = [key]
    benchmark = SimpleNamespace(_impl=SimpleNamespace(data_generator=generator_for(config)))
    assert not _manifest_identity_matches(benchmark, first_manifest)
    assert generate(config) == organized
    assert pq.read_table(organized).column(key).to_pylist() == [1, 2, 2, 3]
    next_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert next_manifest["data_generation_identity_hash"] != first_manifest["data_generation_identity_hash"]
    assert len(writes) == 3
    assert generate(None) == raw
    assert len(writes) == 4


def test_native_customer_address_organization_preserves_declared_values(tmp_path, monkeypatch):
    table = "customer_address"
    rows = [
        "1|00001|001|First|ST||City|County|WA|01234|US|-5.25|House|",
        "2|00002|002|Second|RD|01|City|County|WA|1234|US||House|",
        "3|00003||Third|RD|||County|WA||US|0.10||",
    ]
    rows.append(rows[0])
    _install_input(monkeypatch, table, rows=rows)
    config = DataOrganizationConfig(table_configs={table: [SortColumn("ca_zip", SortOrder.DESC)]})
    generator = TPCDSDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    generator.validator.table_expectations.clear()
    organized = pq.read_table(generator.generate()[table][0])

    assert organized.schema.field("ca_zip").type == pa.string()
    assert pa.types.is_decimal(organized.schema.field("ca_gmt_offset").type)
    assert organized.column("ca_zip").to_pylist() == ["1234", "01234", "01234", None]
    expected = [
        tuple(
            None if not value else int(value) if index == 0 else Decimal(value) if index == 11 else value
            for index, value in enumerate(row[:-1].split("|"))
        )
        for row in rows
    ]
    assert Counter(tuple(row.values()) for row in organized.to_pylist()) == Counter(expected)
    assert (tmp_path / f"{table}.dat").read_bytes() == ("\n".join(rows) + "\n").encode()


@pytest.mark.parametrize(("output_format", "dependency"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_native_organized_table_format_can_be_read_and_reused(tmp_path, monkeypatch, output_format, dependency):
    pytest.importorskip(dependency)
    if output_format == "iceberg":
        pytest.importorskip("sqlalchemy")
    writes = _install_input(monkeypatch, "region")
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format=output_format, table_configs={"region": [SortColumn("r_regionkey")]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    generator.validator.table_expectations.clear()
    output = generator.generate()["region"]
    if output_format == "delta":
        from deltalake import DeltaTable

        table = DeltaTable(str(output)).to_pyarrow_table()
    else:
        from pyiceberg.table import StaticTable

        from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

        metadata = resolve_iceberg_metadata_file(output)
        assert metadata is not None
        table = StaticTable.from_metadata(str(metadata)).scan().to_arrow()
    assert sorted(table.column("r_regionkey").to_pylist()) == [1, 2, 2, 3]
    assert table.column("r_comment").null_count == 1

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    entry = manifest["tables"]["region"]["formats"][output_format][0]
    assert entry["is_directory"]
    assert entry["row_count"] == 4
    assert not FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / "_datagen_manifest.json",
        tmp_path,
        output_format,
        {},
        ConversionOptions(validate_row_count=True),
    )
    assert generator.generate()["region"] == output
    assert len(writes) == 1
    with pytest.raises(DatagenBackendError, match=f"Cannot convert organized {output_format} tables to parquet"):
        FormatConversionOrchestrator().convert_benchmark_tables(
            tmp_path / "_datagen_manifest.json", tmp_path, "parquet", {}
        )


def test_ai_alias_rejects_cache_from_a_different_source_layout(tmp_path, monkeypatch):
    _install_input(monkeypatch, "region", complete=True)
    organized = {"table_configs": {"region": [{"name": "r_regionkey", "order": "desc"}]}}

    ai = AIPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, data_organization=organized)
    bind_datagen_backend(ai, "native", "0.3.0")
    ai.generate_data()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert ai.manifest_matches_datagen_identity(manifest)
    assert pq.read_table(ai.tables["region"]).column("r_regionkey").to_pylist() == [3, 2, 2, 1]

    unorganized = AIPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    bind_datagen_backend(unorganized, "native", "0.3.0")
    assert not unorganized.manifest_matches_datagen_identity(manifest)
    unorganized.generate_data()
    assert unorganized.tables["region"].read_text(encoding="utf-8").splitlines() == ROWS


@pytest.mark.parametrize(
    ("generator_type", "table", "key"),
    [(TPCHDataGenerator, "region", "r_regionkey"), (TPCDSDataGenerator, "reason", "r_reason_sk")],
)
def test_legacy_organized_manifest_rejects_the_old_row_group_policy(tmp_path, generator_type, table, key):
    def generator_for(config):
        generator = generator_type(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
        generator.datagen_binding = BoundDatagenBackend("legacy", None)
        return generator

    raw = tmp_path / (f"{table}.tbl" if table == "region" else f"{table}.dat")
    raw.write_text("\n".join(ROWS) + "\n", encoding="utf-8")
    source_paths = {table: raw if table == "region" else [raw]}
    manifest_path = tmp_path / "_datagen_manifest.json"
    generator_for(None)._write_manifest(tmp_path, source_paths)
    historical = json.loads(manifest_path.read_bytes())

    config = DataOrganizationConfig(table_configs={table: [SortColumn(key)]})
    generator = generator_for(config)
    assert not generator.manifest_matches_datagen_identity(historical)
    paths = generator._apply_data_organization(tmp_path, source_paths)
    generator._write_manifest(tmp_path, paths)
    manifest = json.loads(manifest_path.read_bytes())
    assert generator.manifest_matches_datagen_identity(manifest)
    assert manifest["data_organization"]["row_group_size"] == 122_880
    assert manifest["parquet_table_layouts"][table]["row_group_size"] == len(ROWS)
    assert not generator_for(None).manifest_matches_datagen_identity(manifest)
    config.row_group_size = 1_000_000
    assert not generator.manifest_matches_datagen_identity(manifest)
    generator._write_manifest(tmp_path, generator._apply_data_organization(tmp_path, source_paths))
    old_policy = json.loads(manifest_path.read_bytes())
    assert manifest["data_generation_identity_hash"] != old_policy["data_generation_identity_hash"]


def test_legacy_tpch_streaming_organizes_compressed_rows_and_rejects_false_history(tmp_path, monkeypatch):
    generator = TPCHDataGenerator(
        scale_factor=2,
        parallel=1,
        output_dir=tmp_path,
        compress_data=True,
        compression_type="gzip",
        data_organization=DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey")]}),
    )
    generator.datagen_binding = BoundDatagenBackend("legacy", None)
    raw = tmp_path / "region.tbl.gz"

    def stream_tables(output_dir):
        with gzip.open(raw, "wt", encoding="utf-8") as stream:
            stream.write("\n".join(ROWS) + "\n")
        return {"region": raw}

    monkeypatch.setattr(generator, "_check_stdout_support", lambda: True)
    monkeypatch.setattr(generator, "_run_streaming_dbgen", stream_tables)
    paths = generator._regenerate(tmp_path, tmp_path, None)

    assert pq.read_table(paths["region"]).column("r_regionkey").to_pylist() == [1, 2, 2, 3]
    manifest_path = tmp_path / "_datagen_manifest.json"
    organized = json.loads(manifest_path.read_bytes())
    assert generator.manifest_matches_datagen_identity(organized)

    generator._write_manifest(tmp_path, {"region": raw})
    historical = json.loads(manifest_path.read_bytes())
    assert "data_organization" not in historical
    historical["data_organization"] = organized["data_organization"]
    assert not generator.manifest_matches_datagen_identity(historical)


@pytest.mark.parametrize(("output_format", "dependency"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_legacy_tpcds_reuses_mixed_lake_and_delimited_manifest(tmp_path, monkeypatch, output_format, dependency):
    from benchbox.core.manifest.io import load_manifest
    from benchbox.core.manifest.models import ManifestV2

    pytest.importorskip(dependency)
    if output_format == "iceberg":
        pytest.importorskip("sqlalchemy")
    reason = tmp_path / "reason.dat"
    reason.write_text("2|B|second|\n1|A|first|\n", encoding="utf-8")
    income = tmp_path / "income_band.dat"
    income.write_text("1|0|100|\n", encoding="utf-8")
    generator = TPCDSDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        compress_data=False,
        data_organization=DataOrganizationConfig(
            output_format=output_format, table_configs={"reason": [SortColumn("r_reason_sk")]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("legacy", None)
    generator.validator.table_expectations.clear()
    monkeypatch.setattr(generator, "dsdgen_available", True)
    unrelated = tmp_path / "organized" / output_format / "reason"
    unrelated.mkdir(parents=True)
    notes = unrelated / "notes.txt"
    notes.write_text("keep", encoding="utf-8")
    paths = generator._apply_organization_to_existing(tmp_path)

    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest = load_manifest(manifest_path)
    assert isinstance(manifest, ManifestV2)
    (entry,) = manifest.tables["reason"].formats[output_format]
    (stored,) = paths["reason"]
    assert tmp_path / entry.path == stored
    assert entry.is_directory
    assert entry.row_count == 2
    assert entry.size_bytes == sum(path.stat().st_size for path in stored.rglob("*") if path.is_file())
    assert manifest.tables["income_band"].formats["tbl"][0].path == income.name

    original = manifest_path.read_bytes()
    assert generator.generate() == paths
    assert manifest_path.read_bytes() == original

    delimited = TPCDSDataGenerator(scale_factor=0.01, output_dir=tmp_path, compress_data=False)
    delimited._write_manifest(tmp_path, {"reason": [reason], "income_band": [income]})

    assert not _check_table_directory_collisions(tmp_path, json.loads(manifest_path.read_bytes())["tables"])
    assert stored.is_dir()
    assert notes.read_text(encoding="utf-8") == "keep"


def test_legacy_tpcds_mixed_conversion_preserves_organized_parquet_metadata(tmp_path):
    from benchbox.core.manifest.io import load_manifest
    from benchbox.core.manifest.models import ManifestV2

    reason = tmp_path / "reason.dat"
    reason.write_text("2|B|second|\n1|A|first|\n", encoding="utf-8")
    income = tmp_path / "income_band.dat"
    income.write_text("1|0|100|\n", encoding="utf-8")
    generator = TPCDSDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(table_configs={"reason": [SortColumn("r_reason_sk")]}),
    )
    generator.datagen_binding = BoundDatagenBackend("legacy", None)
    paths = generator._apply_data_organization(tmp_path, {"reason": [reason], "income_band": [income]})
    generator._write_manifest(tmp_path, paths)

    manifest_path = tmp_path / "_datagen_manifest.json"
    written = json.loads(manifest_path.read_bytes())
    historical = {
        **written,
        "version": 1,
        "tables": {name: next(iter(table["formats"].values())) for name, table in written["tables"].items()},
    }
    assert not generator.manifest_matches_datagen_identity(historical)
    manifest = load_manifest(manifest_path)
    assert isinstance(manifest, ManifestV2)
    organized_entry = manifest.tables["reason"].formats["parquet"][0]
    assert organized_entry.metadata["parquet_writer"] == ORGANIZED_PARQUET_WRITER
    results = FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", generator._build_schema_registry()
    )

    assert set(results) == {"income_band"}
    assert pq.read_table(tmp_path / "income_band.parquet").column("ib_income_band_sk").to_pylist() == [1]
    converted = load_manifest(manifest_path)
    assert isinstance(converted, ManifestV2)
    assert converted.tables["reason"].formats["parquet"][0].metadata == organized_entry.metadata


def test_legacy_data_vault_consumes_raw_peer_of_organized_input(tmp_path):
    import duckdb

    from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer

    raw = tmp_path / "region.tbl"
    raw.write_bytes(("\n".join(ROWS) + "\n").encode())
    generator = TPCHDataGenerator(
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]}),
    )
    paths = generator._apply_data_organization(tmp_path, {"region": raw})
    assert pq.read_table(paths["region"]).column("r_regionkey").to_pylist() == [3, 2, 2, 1]
    with duckdb.connect() as conn:
        DataVaultETLTransformer()._load_tpch_tables(conn, tmp_path, ["hub_region"])
        assert conn.execute("SELECT r_regionkey, r_name FROM region ORDER BY r_regionkey").fetchall() == [
            (1, "B"),
            (2, "A"),
            (2, "A"),
            (3, "B"),
        ]


def test_legacy_staging_uses_delimited_source_not_organized_peer(tmp_path):
    import pyarrow as pa

    from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator

    source = tmp_path / "orders.tbl"
    source.write_bytes(b"2|second|\n1|first|\n")
    pq.write_table(pa.table({"o_orderkey": [1, 2]}), tmp_path / "orders.parquet")
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    staged = generator._generate_staging_table_files()["orders_stage"]
    assert staged.read_bytes() == b"2|second\n1|first\n"


def test_failed_iceberg_layout_removes_only_its_own_work_directory(tmp_path, monkeypatch):
    _install_input(monkeypatch, "region")
    sibling = tmp_path / "organized" / "iceberg" / "user"
    sibling.mkdir(parents=True)
    (sibling / "notes.txt").write_bytes(b"keep")
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format="iceberg", table_configs={"region": [SortColumn("invalid_key")]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    with pytest.raises(ValueError, match="invalid_key"):
        generator.generate()
    assert list(sibling.parent.iterdir()) == [sibling]
    assert (sibling / "notes.txt").read_bytes() == b"keep"


def test_aggregate_state_rejects_unmanifested_source_under_a_relocated_output_root(tmp_path, monkeypatch):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    monkeypatch.chdir(tmp_path)
    source = tmp_path / f"tpch_{format_scale_factor(0.01)}"
    source.mkdir()
    row = "1|2|3|4|5.00|6.00|0.01|0.02|N|O|1996-01-01|1996-01-02|1996-01-03|NONE|AIR|c|"
    (source / "lineitem.tbl").write_text(row + "\n", encoding="utf-8")
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)


def test_wrapper_identity_defers_to_the_implementation_before_its_generator():
    rejecting = SimpleNamespace(manifest_matches_datagen_identity=lambda manifest: False)
    accepting = SimpleNamespace(manifest_matches_datagen_identity=lambda manifest: True)
    wrapper = SimpleNamespace(
        _impl=SimpleNamespace(manifest_matches_datagen_identity=lambda m: False, data_generator=accepting)
    )
    assert not _manifest_identity_matches(wrapper, {})
    assert not _manifest_identity_matches(SimpleNamespace(_impl=SimpleNamespace(data_generator=rejecting)), {})
    assert _manifest_identity_matches(SimpleNamespace(_impl=SimpleNamespace(data_generator=object())), {})
