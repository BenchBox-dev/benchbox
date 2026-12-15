from __future__ import annotations

import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.read_primitives.generator import ReadPrimitivesDataGenerator
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _manifest_identity_matches
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_version import PARQUET_WRITER, manifest_datagen_is_current
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import ORGANIZED_PARQUET_WRITER, bind_datagen_backend, read_parquet_writer

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROWS = ["2|A|second|", "1|B|first|", "3|B||", "2|A|second|"]


def _install_input(monkeypatch, table, extra_table=None, *, rows=ROWS):
    writes = []

    def write_tables(benchmark, scale, output_dir, **kwargs):
        writes.append(benchmark)
        inputs = {table: rows}
        if extra_table is not None:
            inputs[extra_table] = ["7|", "8|", "7|", "9|"]
        stats = []
        for name, table_rows in inputs.items():
            path = output_dir / f"{name}.tbl"
            path.write_bytes(("\n".join(table_rows) + "\n").encode())
            stats.append(SimpleNamespace(table=name, path=path, rows=len(table_rows), bytes=path.stat().st_size))
        return stats

    monkeypatch.setitem(
        sys.modules, "benchbox_datagen", SimpleNamespace(__version__="0.3.0", write_tables=write_tables)
    )
    return writes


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

    raw_bytes = {path: path.read_bytes() for path in (raw, organized.with_name(untreated + raw.suffix))}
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
    reorganized = generate(config)
    assert reorganized != organized
    assert pq.read_table(reorganized).column(key).to_pylist() == [1, 2, 2, 3]
    assert pq.read_table(organized).equals(result)
    next_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert next_manifest["data_generation_identity_hash"] != first_manifest["data_generation_identity_hash"]
    assert len(writes) == 3
    new_raw = generate(None)
    assert new_raw != raw
    assert new_raw.read_bytes() == raw_bytes[raw] == raw.read_bytes()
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
    organized_path = generator.generate()[table][0]
    organized = pq.read_table(organized_path)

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
    assert organized_path.with_suffix(".dat").read_bytes() == ("\n".join(rows) + "\n").encode()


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
    _install_input(monkeypatch, "region")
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


@pytest.mark.parametrize("generator_type", [TPCHDataGenerator, TPCDSDataGenerator])
def test_sample_copy_leaves_prior_generations_and_dataset_lock_in_place(tmp_path, generator_type):
    source = tmp_path / "sample"
    source.mkdir()
    (source / "sample.dat").write_text("sample", encoding="utf-8")
    target = tmp_path / "target"
    generation = target / ".benchbox-generation-earlier"
    generation.mkdir(parents=True)
    data = generation / "old.dat"
    data.write_text("prior rows", encoding="utf-8")
    lock = target / "._datagen_manifest.json.conversion.lock"
    lock.touch()
    inode = lock.stat().st_ino

    generator_type(scale_factor=0.01, output_dir=target)._copy_sample_dataset(source, target)

    assert data.read_text(encoding="utf-8") == "prior rows"
    assert lock.stat().st_ino == inode
    assert (target / "sample.dat").read_text(encoding="utf-8") == "sample"


@pytest.mark.parametrize(("generator_type", "table"), [(TPCHDataGenerator, "region"), (TPCDSDataGenerator, "reason")])
def test_legacy_binding_reuses_verified_native_manifest_paths(tmp_path, monkeypatch, generator_type, table):
    writes = _install_input(monkeypatch, table)
    native = generator_type(scale_factor=0.01, output_dir=tmp_path)
    native.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    original = native.generate()
    manifest_path = tmp_path / "_datagen_manifest.json"
    original_manifest = manifest_path.read_bytes()

    legacy = generator_type(scale_factor=0.01, output_dir=tmp_path)
    legacy.datagen_binding = BoundDatagenBackend("legacy")
    legacy.validator.table_expectations.clear()
    if isinstance(legacy, TPCHDataGenerator):
        legacy._dbgen_exe = tmp_path / "dbgen"
    else:
        legacy.dsdgen_available = True

    assert legacy.generate() == original
    assert manifest_path.read_bytes() == original_manifest
    assert len(writes) == 1


def test_failed_iceberg_layout_preserves_the_published_generation(tmp_path, monkeypatch):
    _install_input(monkeypatch, "region")
    initial = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    initial.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    previous = initial.generate()["region"]
    (tmp_path / "region.tbl").write_text("previous flat data", encoding="utf-8")
    manifest_path = tmp_path / "_datagen_manifest.json"
    original_manifest = manifest_path.read_bytes()
    original_data = previous.read_bytes()
    sibling = tmp_path / "organized" / "iceberg" / "user"
    sibling.mkdir(parents=True)
    (sibling / "notes.txt").write_bytes(b"keep")
    generator = TPCHDataGenerator(
        scale_factor=0.1,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format="iceberg", table_configs={"region": [SortColumn("invalid_key")]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    with pytest.raises(ValueError, match="invalid_key"):
        generator.generate()
    assert manifest_path.read_bytes() == original_manifest
    assert previous.read_bytes() == original_data
    assert (tmp_path / "region.tbl").read_text(encoding="utf-8") == "previous flat data"
    assert (sibling / "notes.txt").read_bytes() == b"keep"


def test_aggregate_state_finds_native_source_under_a_relocated_output_root(tmp_path):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    source = tmp_path / f"tpch_{format_scale_factor(0.01)}"
    source.mkdir()
    row = "1|2|3|4|5.00|6.00|0.01|0.02|N|O|1996-01-01|1996-01-02|1996-01-03|NONE|AIR|c|"
    path = source / "lineitem.tbl"
    path.write_text(row + "\n", encoding="utf-8")
    manifest = {
        "benchmark": "tpch",
        "generator_backend": "benchbox-datagen",
        "tables": {"lineitem": {"formats": {"tbl": [{"path": path.name, "size_bytes": path.stat().st_size}]}}},
    }
    (source / "_datagen_manifest.json").write_text(json.dumps(manifest))
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)

    cache = benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)
    assert pq.read_table(cache / "data.parquet").column("l_orderkey").to_pylist() == [1]


def test_wrapper_identity_defers_to_the_implementation_before_its_generator():
    rejecting = SimpleNamespace(manifest_matches_datagen_identity=lambda manifest: False)
    accepting = SimpleNamespace(manifest_matches_datagen_identity=lambda manifest: True)
    wrapper = SimpleNamespace(
        _impl=SimpleNamespace(manifest_matches_datagen_identity=lambda m: False, data_generator=accepting)
    )
    assert not _manifest_identity_matches(wrapper, {})
    assert not _manifest_identity_matches(SimpleNamespace(_impl=SimpleNamespace(data_generator=rejecting)), {})
    assert _manifest_identity_matches(SimpleNamespace(_impl=SimpleNamespace(data_generator=object())), {})
