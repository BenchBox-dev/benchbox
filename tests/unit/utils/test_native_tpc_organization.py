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


def test_read_primitives_native_organization_keeps_delimited_inputs(monkeypatch, tmp_path: Path):
    wheel = pytest.importorskip("benchbox_datagen")
    monkeypatch.setenv(
        "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON",
        json.dumps(
            DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]}).to_dict()
        ),
    )
    generator = ReadPrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    generator.tpch_generator.datagen_binding = BoundDatagenBackend("native", wheel.__version__)

    result = generator.generate_data(["region"])
    parquet = pq.read_table(result["region"])
    assert parquet.column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]
    raw_rows = (tmp_path / "region.tbl").read_text(encoding="utf-8").splitlines()
    assert [int(row.split("|")[0]) for row in raw_rows] == list(range(5))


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


def test_obt_reader_consumes_same_rows_and_raw_identity_across_source_layouts(tmp_path, monkeypatch):
    import duckdb

    _install_input(monkeypatch, "reason")
    source_dir = tmp_path / "source"
    output_dir = tmp_path / "obt"
    config = {"table_configs": {"reason": [{"name": "r_reason_sk", "order": "desc"}]}}

    def create_obt(organization):
        obt = TPCDSOBTBenchmark(
            scale_factor=0.01, output_dir=output_dir, tpcds_source_dir=source_dir, data_organization=organization
        )
        bind_datagen_backend(obt, "native", "0.3.0")
        obt.data_generator.validator.table_expectations.clear()
        return obt

    def load_rows(obt):
        transformer = obt.obt_transformer
        source = transformer._resolve_source_path(source_dir, "reason")
        with duckdb.connect() as conn:
            conn.execute(transformer._read_csv_sql(source, "reason", ["key", "reason_id", "description"]))
            return conn.execute("SELECT key, reason_id, description FROM reason ORDER BY key").fetchall()

    plain = create_obt(None)
    plain.data_generator.generate()
    plain_identity = plain._current_source_identity(plain._source_provenance())
    expected = [(1, "B", "first"), (2, "A", "second"), (2, "A", "second"), (3, "B", None)]
    assert load_rows(plain) == expected

    sorted_obt = create_obt(config)
    assert not sorted_obt._source_layout_is_current()
    (organized,) = sorted_obt.data_generator.generate()["reason"]
    assert sorted_obt._source_layout_is_current()
    assert pq.read_table(organized).column("r_reason_sk").to_pylist() == [3, 2, 2, 1]
    assert load_rows(sorted_obt) == expected
    assert sorted_obt._current_source_identity(sorted_obt._source_provenance()) == plain_identity
    assert not plain._source_layout_is_current()

    direct = create_obt({"table_configs": {OBT_TABLE_NAME: [{"name": "sold_date_sk"}]}})
    with pytest.raises(DatagenBackendError, match="derived OBT output is not supported"):
        direct.generate_data()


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


@pytest.mark.parametrize("benchmark_name", ["write_primitives", "transaction_primitives"])
def test_native_staging_owns_source_manifest_at_custom_root(tmp_path, monkeypatch, benchmark_name):
    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.datagen_manifest import read_source_manifest

    wheel = pytest.importorskip("benchbox_datagen")
    benchmark_type = {
        "write_primitives": WritePrimitivesBenchmark,
        "transaction_primitives": TransactionPrimitivesBenchmark,
    }[benchmark_name]
    custom_root = tmp_path / "custom"
    custom_root.mkdir()
    foreign_orders = custom_root / "orders.tbl"
    foreign_orders.write_bytes(b"existing user file\n")

    def create(config):
        benchmark = benchmark_type(scale_factor=0.01, output_dir=tmp_path / "initial", data_organization=config)
        bind_datagen_backend(benchmark, "native", wheel.__version__)
        benchmark.output_dir = custom_root
        generator = benchmark.data_generator
        monkeypatch.setattr(generator, "check_bulk_load_files_exist", lambda: True)
        return benchmark, generator

    layout = {"table_configs": {"orders": [{"name": "o_orderkey", "order": "desc"}]}}
    benchmark, generator = create(layout)
    old_manifest = {"benchmark": benchmark_name, "generator_backend": "benchbox-datagen"}
    assert not _manifest_identity_matches(benchmark, old_manifest)

    benchmark.generate_data()
    paths = benchmark.tables
    source_dir = generator.source_dir
    assert source_dir.parent == custom_root
    source_manifest = read_source_manifest(source_dir)
    derived_manifest = read_source_manifest(custom_root)
    assert source_manifest["benchmark"] == "tpch"
    assert derived_manifest["benchmark"] == benchmark_name
    assert not read_source_manifest(tmp_path / "initial")
    assert derived_manifest["source_provenance"]["generator_backend_version"] == wheel.__version__
    assert derived_manifest["source_provenance"]["data_organization"] == source_manifest["data_organization"]
    assert (custom_root / derived_manifest["tables"]["orders"]["formats"]["parquet"][0]["path"]) == paths["orders"]
    source_entry = source_manifest["tables"]["orders"]["formats"]["parquet"][0]
    derived_entry = derived_manifest["tables"]["orders"]["formats"]["parquet"][0]
    assert derived_entry["metadata"] == source_entry["metadata"]
    assert derived_entry["metadata"]["parquet_writer"] == ORGANIZED_PARQUET_WRITER
    raw = (source_dir / "orders.tbl").read_bytes()
    staged = paths["orders_stage"].read_bytes()
    assert staged == b"".join(row.rstrip(b"|") + b"\n" for row in raw.splitlines())
    keys = pq.read_table(paths["orders"], columns=["o_orderkey"]).column(0).to_pylist()
    assert keys == sorted((int(row.split(b"|", 1)[0]) for row in raw.splitlines()), reverse=True)
    config = BenchmarkConfig(name=benchmark_name, display_name=benchmark_name, scale_factor=0.01)
    assert _validate_manifest_if_present(benchmark, config)[0]

    next_benchmark, _ = create(None)
    assert not _validate_manifest_if_present(next_benchmark, config)[0]
    next_benchmark.generate_data()
    next_paths = next_benchmark.tables
    next_source = read_source_manifest(source_dir)
    assert "data_organization" not in next_source
    assert next_paths["orders"] == source_dir / "orders.tbl"
    assert next_paths["orders"].read_bytes() == raw
    assert next_paths["orders_stage"].read_bytes() == staged
    assert _validate_manifest_if_present(next_benchmark, config)[0]
    assert foreign_orders.read_bytes() == b"existing user file\n"


def test_native_datavault_refreshes_organized_source_without_rewriting_vault(tmp_path):
    from benchbox.core.datavault.benchmark import DataVaultBenchmark
    from benchbox.utils.datagen_manifest import read_source_manifest
    from benchbox.utils.datagen_version import resolve_manifest_datagen_hash

    wheel = pytest.importorskip("benchbox_datagen")
    source_dir = tmp_path / "tpch"
    output_dir = tmp_path / "vault"

    def create(config):
        benchmark = DataVaultBenchmark(scale_factor=0.01, output_dir=output_dir, data_organization=config)
        benchmark._tpch_source_dir = source_dir
        bind_datagen_backend(benchmark, "native", wheel.__version__)
        return benchmark

    organized = create({"table_configs": {"region": [{"name": "r_regionkey", "order": "desc"}]}})
    outputs = organized.generate_data()
    assert pq.read_table(source_dir / "region.parquet").column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]
    raw_input = (source_dir / "region.tbl").read_bytes()
    region = outputs["hub_region"].read_bytes()
    assert len(region.splitlines()) == len(raw_input.splitlines()) == 5
    vault_manifest = read_source_manifest(output_dir)
    assert vault_manifest["source_provenance"]["generator_backend"] == "benchbox-datagen"
    assert vault_manifest["source_provenance"]["generator_backend_version"] == wheel.__version__
    assert "data_organization" not in vault_manifest["source_provenance"]
    assert organized.manifest_matches_datagen_identity(vault_manifest)
    old = {key: value for key, value in vault_manifest.items() if key != "source_provenance"}
    assert not organized.manifest_matches_datagen_identity(old)

    plain = create(None)
    assert not plain.manifest_matches_datagen_identity(vault_manifest)
    assert plain.generate_data() == outputs
    assert "data_organization" not in read_source_manifest(source_dir)
    assert (source_dir / "region.tbl").read_bytes() == raw_input
    assert outputs["hub_region"].read_bytes() == region
    next_manifest = read_source_manifest(output_dir)
    assert next_manifest["load_timestamp"] == vault_manifest["load_timestamp"]
    assert plain.manifest_matches_datagen_identity(next_manifest)
    assert resolve_manifest_datagen_hash(next_manifest) == resolve_manifest_datagen_hash(vault_manifest)


def test_aggregate_state_finds_native_source_under_a_relocated_output_root(tmp_path):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    source = tmp_path / f"tpch_{format_scale_factor(0.01)}"
    source.mkdir()
    row = "1|2|3|4|5.00|6.00|0.01|0.02|N|O|1996-01-01|1996-01-02|1996-01-03|NONE|AIR|c|"
    (source / "lineitem.tbl").write_text(row + "\n", encoding="utf-8")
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
