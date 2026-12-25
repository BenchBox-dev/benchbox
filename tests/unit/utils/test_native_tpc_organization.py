from __future__ import annotations

import hashlib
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
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _manifest_identity_matches
from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.core.tpch_skew.generator import TPCHSkewDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_contract import recorded_output_stamp
from benchbox.utils.datagen_manifest import file_sha256
from benchbox.utils.datagen_version import (
    PARQUET_WRITER,
    compute_datagen_identity_hash,
    manifest_datagen_is_current,
)
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import bind_datagen_backend, build_library_layout, read_parquet_writer
from tests.native_contract_stub import registry_contract_manifest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

EXPECTED_PARQUET_WRITER = "benchbox-datagen-0"
TPCH_TABLES = ("customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier")
ROWS = ["2|A|second|", "1|B|first|", "3|B||", "2|A|second|"]


def _table_from_rows(table_name: str, table_rows: list[str]) -> pa.Table:
    if table_name == "region":
        cols = ("r_regionkey", "r_name", "r_comment")
    elif table_name == "reason":
        cols = ("r_reason_sk", "r_reason_id", "r_reason_desc")
    elif table_name == "customer_address":
        cols = (
            "ca_address_sk",
            "ca_address_id",
            "ca_street_number",
            "ca_street_name",
            "ca_street_type",
            "ca_suite_number",
            "ca_city",
            "ca_county",
            "ca_state",
            "ca_zip",
            "ca_country",
            "ca_gmt_offset",
            "ca_location_type",
        )
    else:
        cols = ("key",)
    parsed = [row.rstrip("|").split("|") for row in table_rows]
    arrays: dict[str, pa.Array] = {}
    for idx, col in enumerate(cols):
        raw_vals = [r[idx] if idx < len(r) else "" for r in parsed]
        if idx == 0:
            arrays[col] = pa.array([int(v) if v else None for v in raw_vals], type=pa.int64())
        elif col == "ca_gmt_offset":
            arrays[col] = pa.array([Decimal(v) if v else None for v in raw_vals], type=pa.decimal128(5, 2))
        else:
            arrays[col] = pa.array([v if v != "" else None for v in raw_vals], type=pa.string())
    return pa.table(arrays)


def _install_input(monkeypatch, table, extra_table=None, *, rows=ROWS):
    writes: list[dict] = []

    def write_tables(benchmark, scale, output_dir, **kwargs):
        writes.append({"benchmark": benchmark, "kwargs": dict(kwargs)})
        inputs = {table: rows}
        if extra_table is not None:
            inputs[extra_table] = ["7|", "8|", "7|", "9|"]
        selected = kwargs.get("tables")
        if selected is not None:
            inputs = {k: v for k, v in inputs.items() if k in selected}
        requested = selected if selected is not None else (TPCDS_TABLE_NAMES if benchmark == "tpcds" else TPCH_TABLES)
        for name in requested:
            inputs.setdefault(name, ["1|"])
        table_format = kwargs.get("format", "tbl")
        layout = kwargs.get("layout") or {}
        stats = []
        for name, table_rows in inputs.items():
            if table_format == "parquet":
                pa_table = _table_from_rows(name, table_rows)
                table_layout = layout.get(name, {})
                sort_keys: list[tuple[str, str]] = []
                for pcol in table_layout.get("partition_by") or []:
                    col_name = pcol["column"] if isinstance(pcol, dict) else pcol
                    sort_keys.append((col_name, "ascending"))
                cluster = table_layout.get("clustering")
                if cluster:
                    for ccol in cluster.get("columns") or []:
                        sort_keys.append((ccol, "ascending"))
                for scol in table_layout.get("sort") or []:
                    direction = "descending" if scol.get("direction") == "desc" else "ascending"
                    sort_keys.append((scol["column"], direction))
                if sort_keys:
                    pa_table = pa_table.sort_by(sort_keys)
                spec_bytes = json.dumps(table_layout, sort_keys=True).encode()
                layout_hash = hashlib.sha256(spec_bytes).hexdigest()
                rg_rows = (table_layout.get("parquet") or {}).get("row_group_rows") or 122_880
                metadata = {
                    b"benchbox.parquet_writer": EXPECTED_PARQUET_WRITER.encode(),
                    b"benchbox.parquet_row_group_rows": str(rg_rows).encode(),
                    b"benchbox.layout_hash": layout_hash.encode(),
                }
                pa_table = pa_table.replace_schema_metadata(metadata)
                codec = kwargs.get("compression") or "none"
                pq_codec = "NONE" if codec == "none" else codec.upper()
                path = output_dir / f"{name}.parquet"
                pq.write_table(pa_table, path, row_group_size=rg_rows, compression=pq_codec)
                stats.append(
                    SimpleNamespace(
                        table=name,
                        path=path,
                        rows=pa_table.num_rows,
                        bytes=path.stat().st_size,
                        layout_hash=layout_hash,
                        row_groups=pq.read_metadata(path).num_row_groups,
                        sha256=file_sha256(path),
                        parquet_writer=EXPECTED_PARQUET_WRITER,
                    )
                )
            else:
                path = output_dir / f"{name}.tbl"
                path.write_bytes(("\n".join(table_rows) + "\n").encode())
                stats.append(
                    SimpleNamespace(
                        table=name,
                        path=path,
                        rows=len(table_rows),
                        bytes=path.stat().st_size,
                        layout_hash=None,
                        row_groups=None,
                        sha256=None,
                        parquet_writer=None,
                    )
                )
        return stats

    fake_module = SimpleNamespace(
        __version__="0.4.7", write_tables=write_tables, output_contract_manifest=registry_contract_manifest
    )
    monkeypatch.setattr("benchbox.utils.native_datagen.load_benchbox_datagen", lambda: fake_module)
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
        generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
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
    assert not raw.exists()
    assert first_manifest["generator_backend"] == "benchbox-datagen"
    assert first_manifest["generator_backend_version"] == "0.4.7"

    writes_after_first_org = len(writes)
    assert generate(config) == organized
    assert len(writes) == writes_after_first_org
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == first_manifest

    untreated_raw = tmp_path / f"{untreated}{raw.suffix}"
    raw_bytes = {untreated_raw: untreated_raw.read_bytes()}
    converter = FormatConversionOrchestrator()
    schemas = {untreated: {"name": untreated, "columns": [{"name": "key", "type": "INTEGER"}]}}
    options = ConversionOptions(compression="gzip", row_group_size=3, validate_row_count=True)
    converted = converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas, options)
    converted_path = converted[untreated].output_files[0]
    assert Counter(pq.read_table(converted_path).column("key").to_pylist()) == Counter([7, 8, 7, 9])
    assert table not in converted
    assert pq.read_table(organized).equals(result)
    assert len(writes) == writes_after_first_org
    mixed_bytes = manifest_path.read_bytes()
    mixed = json.loads(mixed_bytes)
    assert mixed["data_generation_identity_hash"] == first_manifest["data_generation_identity_hash"]
    assert mixed["parquet_data_generation_identity_hash"] != first_manifest["parquet_data_generation_identity_hash"]
    assert mixed["parquet_writer"] == "+".join(sorted([EXPECTED_PARQUET_WRITER, PARQUET_WRITER]))
    assert "parquet_row_group_size" not in mixed
    assert manifest_datagen_is_current(mixed, expected_backend="native", expected_table_format="parquet")
    for name, path, writer, group_size, codec in [
        (table, organized, EXPECTED_PARQUET_WRITER, 2, "UNCOMPRESSED"),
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

    changed_key_config = DataOrganizationConfig(
        table_configs={table: [SortColumn(key, SortOrder.ASC)]},
        compression="none",
        row_group_size=2,
    )
    benchmark = SimpleNamespace(_impl=SimpleNamespace(data_generator=generator_for(changed_key_config)))
    assert not _manifest_identity_matches(benchmark, first_manifest)
    assert generate(changed_key_config) == organized
    assert pq.read_table(organized).column(key).to_pylist() == [1, 2, 2, 3]
    next_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert next_manifest["data_generation_identity_hash"] != first_manifest["data_generation_identity_hash"]
    assert len(writes) > writes_after_first_org
    writes_before_plain = len(writes)
    assert generate(None) == raw
    assert len(writes) > writes_before_plain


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
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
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
    assert not (tmp_path / f"{table}.dat").exists()


@pytest.mark.parametrize(("output_format", "dependency"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_native_organized_table_format_can_be_read_and_reused(tmp_path, monkeypatch, output_format, dependency):
    pytest.importorskip(dependency)
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format=output_format, table_configs={"region": [SortColumn("r_name", SortOrder.DESC)]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    generator.validator.table_expectations.clear()
    output = generator.generate()["region"]
    if output_format == "delta":
        from deltalake import DeltaTable

        table = DeltaTable(str(output)).to_pyarrow_table()
    else:
        from benchbox.utils.iceberg_layout import open_static_iceberg_table, resolve_iceberg_metadata_file

        metadata = resolve_iceberg_metadata_file(output)
        assert metadata is not None
        table = open_static_iceberg_table(metadata).scan().to_arrow()
    assert table.column("r_name").to_pylist() == ["MIDDLE EAST", "EUROPE", "ASIA", "AMERICA", "AFRICA"]
    assert table.column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    entry = manifest["tables"]["region"]["formats"][output_format][0]
    assert entry["is_directory"]
    assert entry["row_count"] == 5
    assert not FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / "_datagen_manifest.json",
        tmp_path,
        output_format,
        {},
        ConversionOptions(validate_row_count=True),
    )
    mtimes = {path: path.stat().st_mtime_ns for path in output.rglob("*.parquet")}
    assert generator.generate()["region"] == output
    assert {path: path.stat().st_mtime_ns for path in output.rglob("*.parquet")} == mtimes
    with pytest.raises(DatagenBackendError, match=f"Cannot convert organized {output_format} tables to parquet"):
        FormatConversionOrchestrator().convert_benchmark_tables(
            tmp_path / "_datagen_manifest.json", tmp_path, "parquet", {}
        )

    assert "layout_hashes" in manifest and "region" in manifest["layout_hashes"]
    if output_format == "delta":
        commit_log = sorted((output / "_delta_log").glob("*.json"))[0]
        commit_log.write_text(commit_log.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    else:
        from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

        metadata_file = resolve_iceberg_metadata_file(output)
        assert metadata_file is not None
        metadata_file.write_text(metadata_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert not generator.manifest_matches_datagen_identity(manifest)


def test_ai_alias_rejects_cache_from_a_different_source_layout(tmp_path, monkeypatch):
    _install_input(monkeypatch, "region")
    organized = {"table_configs": {"region": [{"name": "r_regionkey", "order": "desc"}]}}

    ai = AIPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, data_organization=organized)
    bind_datagen_backend(ai, "native", "0.4.7")
    ai.generate_data()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert ai.manifest_matches_datagen_identity(manifest)
    assert pq.read_table(ai.tables["region"]).column("r_regionkey").to_pylist() == [3, 2, 2, 1]

    unorganized = AIPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    bind_datagen_backend(unorganized, "native", "0.4.7")
    assert not unorganized.manifest_matches_datagen_identity(manifest)
    unorganized.generate_data()
    assert unorganized.tables["region"].read_text(encoding="utf-8").splitlines() == ROWS


@pytest.mark.parametrize(
    ("generator_type", "table", "column"),
    [
        (TPCHDataGenerator, "region", "r_regionkey"),
        (TPCDSDataGenerator, "reason", "r_reason_sk"),
        (TPCHSkewDataGenerator, "region", "r_regionkey"),
    ],
)
def test_legacy_generators_refuse_data_organization_before_writing(tmp_path, generator_type, table, column):
    out_dir = tmp_path / "legacy_out"
    config = DataOrganizationConfig(table_configs={table: [SortColumn(column, SortOrder.DESC)]})
    generator = generator_type(scale_factor=0.01, output_dir=out_dir, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("legacy")
    with pytest.raises(DatagenBackendError, match="legacy generators do not support organized output"):
        generator.generate()
    assert not out_dir.exists() or not list(out_dir.iterdir())


@pytest.mark.parametrize("generator_type", [TPCHDataGenerator, TPCDSDataGenerator, TPCHSkewDataGenerator])
def test_a_legacy_cache_does_not_satisfy_a_requested_layout(tmp_path, generator_type):
    cached = {"tables": {"region": {}, "reason": {}}}
    plain = generator_type(scale_factor=1.0, output_dir=tmp_path)
    plain.datagen_binding = BoundDatagenBackend("legacy")
    if generator_type is TPCHSkewDataGenerator:
        identity = plain.skew_config.datagen_identity()
        cached |= {
            "skew_configuration": identity,
            "skew_configuration_hash": plain.skew_config.datagen_identity_hash(),
            "data_generation_identity_hash": compute_datagen_identity_hash(
                "tpch_skew", identity, output_stamp=recorded_output_stamp({})
            ),
        }
    assert plain.manifest_matches_datagen_identity(cached)
    config = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey")]})
    organized = generator_type(scale_factor=1.0, output_dir=tmp_path, data_organization=config)
    organized.datagen_binding = BoundDatagenBackend("legacy")
    assert not organized.manifest_matches_datagen_identity(cached)


def test_data_vault_transformer_loads_organized_parquet_without_tbl(tmp_path):
    import duckdb

    from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer

    pq.write_table(_table_from_rows("region", ROWS), tmp_path / "region.parquet")
    with duckdb.connect() as conn:
        DataVaultETLTransformer()._load_tpch_tables(conn, tmp_path, ["hub_region"])
        assert conn.execute("SELECT r_regionkey, r_name FROM region ORDER BY r_regionkey").fetchall() == [
            (1, "B"),
            (2, "A"),
            (2, "A"),
            (3, "B"),
        ]


def test_legacy_staging_uses_delimited_source_not_organized_peer(tmp_path):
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
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    with pytest.raises(ValueError, match="invalid_key"):
        generator.generate()
    assert list(sibling.parent.iterdir()) == [sibling]
    assert (sibling / "notes.txt").read_bytes() == b"keep"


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


def test_aggregate_state_finds_native_parquet_source_without_tbl(tmp_path):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    source = tmp_path / f"tpch_{format_scale_factor(0.01)}"
    source.mkdir()
    pq.write_table(pa.table({"l_orderkey": [1, 2], "l_quantity": [5.0, 6.0]}), source / "lineitem.parquet")
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)

    cache = benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)
    assert pq.read_table(cache / "data.parquet").column("l_orderkey").to_pylist() == [1, 2]


def test_layout_hash_mismatch_invalidates_manifest_reuse(tmp_path, monkeypatch):
    _install_input(monkeypatch, "region")
    config = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]})
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    generator.validator.table_expectations.clear()
    generator.generate()

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert generator.manifest_matches_datagen_identity(manifest)
    tampered = {**manifest, "layout_hashes": {"region": "0" * 64}}
    assert not generator.manifest_matches_datagen_identity(tampered)
    missing = {k: v for k, v in manifest.items() if k != "layout_hashes"}
    assert not generator.manifest_matches_datagen_identity(missing)


def test_tsbs_legacy_refuses_data_organization_before_writing(tmp_path):
    from benchbox.core.tsbs_devops.generator import TSBSDevOpsDataGenerator

    out_dir = tmp_path / "tsbs_legacy"
    config = DataOrganizationConfig(table_configs={"cpu": [SortColumn("hostname")]})
    generator = TSBSDevOpsDataGenerator(scale_factor=0.01, output_dir=out_dir, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("legacy")
    with pytest.raises(DatagenBackendError, match="legacy generators do not support organized output"):
        generator.generate()
    assert not out_dir.exists()


def test_primitives_compressed_staging_from_parquet(tmp_path):
    from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator

    pq.write_table(
        pa.table({"o_orderkey": [3, 1, 2], "o_comment": ["c", "a", "b"]}),
        tmp_path / "orders.parquet",
    )
    generator = WritePrimitivesDataGenerator(
        scale_factor=0.01, output_dir=tmp_path, compress_data=True, compression_type="gzip"
    )
    staged = generator._generate_staging_table_files()["orders_stage"]
    assert staged.suffix == ".gz"
    assert staged.is_file()
    assert not (tmp_path / "orders_stage.tbl").exists()


def test_wrapper_identity_defers_to_the_implementation_before_its_generator():
    rejecting = SimpleNamespace(manifest_matches_datagen_identity=lambda manifest: False)
    accepting = SimpleNamespace(manifest_matches_datagen_identity=lambda manifest: True)
    wrapper = SimpleNamespace(
        _impl=SimpleNamespace(manifest_matches_datagen_identity=lambda m: False, data_generator=accepting)
    )
    assert not _manifest_identity_matches(wrapper, {})
    assert not _manifest_identity_matches(SimpleNamespace(_impl=SimpleNamespace(data_generator=rejecting)), {})
    assert _manifest_identity_matches(SimpleNamespace(_impl=SimpleNamespace(data_generator=object())), {})


def test_aggregate_state_handles_derived_write_primitives_manifest_pointing_to_sibling_tpch(tmp_path):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    tpch_dir = tmp_path / f"tpch_{format_scale_factor(0.01)}"
    wp_dir = tmp_path / "write_primitives_0.01"
    tpch_dir.mkdir()
    wp_dir.mkdir()
    pq.write_table(pa.table({"l_orderkey": [1, 2], "l_quantity": [5.0, 6.0]}), tpch_dir / "lineitem.parquet")
    derived_manifest = {
        "version": 2,
        "benchmark": "write_primitives",
        "scale_factor": 0.01,
        "formats": ["parquet"],
        "tables": {
            "lineitem": {
                "formats": {
                    "parquet": [{"path": f"../{tpch_dir.name}/lineitem.parquet", "row_count": 2, "size_bytes": 100}]
                }
            }
        },
    }
    (wp_dir / "_datagen_manifest.json").write_text(json.dumps(derived_manifest), encoding="utf-8")
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=wp_dir)
    cache = benchmark._resolve_aggregate_source_path("lineitem", None, wp_dir, None)
    assert pq.read_table(cache / "data.parquet").column("l_orderkey").to_pylist() == [1, 2]


def test_tpch_skew_organized_existing_data_requires_all_eight_tables(tmp_path):
    config = DataOrganizationConfig(table_configs={"orders": [SortColumn("o_orderkey")]})
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    (tmp_path / "orders.parquet").write_bytes(b"PAR1")
    partial_manifest = {
        "version": 2,
        "benchmark": "tpch_skew",
        "scale_factor": 0.01,
        "formats": ["parquet"],
        "generator_backend": "benchbox-datagen",
        "generator_backend_version": "0.4.7",
        "tables": {"orders": {"formats": {"parquet": [{"path": "orders.parquet", "row_count": 1, "size_bytes": 4}]}}},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(partial_manifest), encoding="utf-8")
    assert not generator._check_existing_data()


def test_tpcds_generate_tables_refuses_legacy_data_organization(tmp_path):
    out_dir = tmp_path / "tpcds_tables_legacy"
    config = DataOrganizationConfig(table_configs={"reason": [SortColumn("r_reason_sk")]})
    generator = TPCDSDataGenerator(scale_factor=0.01, output_dir=out_dir, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("legacy")
    with pytest.raises(DatagenBackendError, match="legacy generators do not support organized output"):
        generator.generate_tables(["reason"])
    assert not out_dir.exists()


def test_tpcds_generate_tables_routes_native_subset_without_dsdgen(tmp_path, monkeypatch):
    _install_input(monkeypatch, "reason")
    config = DataOrganizationConfig(table_configs={"reason": [SortColumn("r_reason_sk", SortOrder.DESC)]})
    generator = TPCDSDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    generator.dsdgen_available = False
    outputs = generator.generate_tables(["reason"])
    assert "reason" in outputs
    assert pq.read_table(outputs["reason"][0]).column("r_reason_sk").to_pylist() == [3, 2, 2, 1]
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["native_table_selection"] == ["reason"]


def test_physical_partitioning_writes_hive_directories_for_parquet_output():
    from benchbox.core.data_organization.validation import resolve_data_organization

    schema = {
        "region": {"columns": [{"name": "r_regionkey", "type": "INTEGER"}, {"name": "r_name", "type": "VARCHAR"}]}
    }
    config = DataOrganizationConfig(
        table_partition_configs={"region": ["r_name"]},
        physical_partitioning=True,
        output_format="parquet",
    )
    assert build_library_layout(resolve_data_organization(config, schema), ["region"]) == {
        "region": {
            "partition_by": ["r_name"],
            "max_partitions": 1024,
            "hive_partitioning": True,
            "parquet": {"row_group_rows": 122_880},
        }
    }


def test_delta_regeneration_drops_previous_partition_spec(tmp_path):
    pytest.importorskip("deltalake")
    from deltalake import DeltaTable

    part_cfg = DataOrganizationConfig(
        output_format="delta",
        table_partition_configs={"region": ["r_name"]},
        physical_partitioning=True,
    )
    gen1 = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=part_cfg)
    gen1.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    gen1.validator.table_expectations.clear()
    first = gen1.generate()["region"]
    assert DeltaTable(str(first)).metadata().partition_columns == ["r_name"]

    flat_cfg = DataOrganizationConfig(
        output_format="delta",
        table_partition_configs={"region": ["r_name"]},
        physical_partitioning=False,
    )
    gen2 = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=flat_cfg)
    gen2.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    gen2.validator.table_expectations.clear()
    second = gen2.generate()["region"]
    assert second != first
    assert DeltaTable(str(second)).metadata().partition_columns == []


def test_aggregate_state_cache_invalidates_when_source_changes(tmp_path):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    source = tmp_path / f"tpch_{format_scale_factor(0.01)}"
    source.mkdir()
    pq.write_table(pa.table({"l_orderkey": [2, 1], "l_quantity": [5.0, 6.0]}), source / "lineitem.parquet")
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    first_cache = benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)
    assert pq.read_table(first_cache / "data.parquet").column("l_orderkey").to_pylist() == [2, 1]

    pq.write_table(pa.table({"l_orderkey": [1, 2, 3], "l_quantity": [6.0, 5.0, 7.0]}), source / "lineitem.parquet")
    second_cache = benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)
    assert second_cache != first_cache
    assert pq.read_table(second_cache / "data.parquet").column("l_orderkey").to_pylist() == [1, 2, 3]


def test_missing_layout_hash_on_organized_table_is_refused(tmp_path):
    from benchbox.utils.datagen_manifest import DataGenerationManifest
    from benchbox.utils.native_datagen import NativeTableFile

    pq_path = tmp_path / "region.parquet"
    pq.write_table(pa.table({"r_regionkey": [1]}), pq_path)
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey")]}),
    )
    manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="tpch", scale_factor=0.01, formats=["parquet"])
    with pytest.raises(DatagenBackendError, match="missing its required layout_hash"):
        generator._add_native_manifest_entry(
            manifest,
            "region",
            NativeTableFile(pq_path, 1, pq_path.stat().st_size, layout_hash=None),
            pq_path,
            "parquet",
        )


def test_coffeeshop_delta_refuses_typed_time_column_before_writing():
    from benchbox.core.data_organization.validation import resolve_data_organization

    schema = {
        "order_lines": {
            "columns": [
                {"name": "order_id", "type": "BIGINT"},
                {"name": "order_time", "type": "TIME"},
            ]
        }
    }
    config = DataOrganizationConfig(
        output_format="delta",
        table_configs={"order_lines": [SortColumn("order_id")]},
    )
    with pytest.raises(ValueError, match="Delta Lake output does not support typed TIME columns"):
        resolve_data_organization(config, schema)


def test_partition_prefix_with_clustering_is_refused_by_name():
    from benchbox.core.data_organization.validation import resolve_data_organization

    schema = {
        "orders": {
            "columns": [
                {"name": "o_custkey", "type": "BIGINT"},
                {"name": "o_orderkey", "type": "BIGINT"},
                {"name": "o_orderstatus", "type": "VARCHAR"},
            ]
        }
    }
    config = DataOrganizationConfig(
        table_partition_configs={"orders": ["o_orderstatus"]},
        table_cluster_configs={"orders": ["o_custkey", "o_orderkey"]},
        output_format="iceberg",
    )
    with pytest.raises(ValueError, match="cannot combine partition columns with clustering"):
        resolve_data_organization(config, schema)
    config.physical_partitioning = True
    assert resolve_data_organization(config, schema).physical_partitioning


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_staging_rows_from_table_formats_match_the_native_order(tmp_path, output_format):
    pytest.importorskip("deltalake" if output_format == "delta" else "pyiceberg")
    from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator
    from benchbox.utils.datagen_manifest import resolve_table_source

    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format=output_format, table_configs={"orders": [SortColumn("o_orderdate")]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.9")
    generator.generate()
    source = resolve_table_source(tmp_path, "orders")
    assert source is not None
    fmt, paths = source
    assert fmt == output_format
    primitives = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path / "primitives")
    with primitives._ordered_arrow_source_batches("orders", fmt, paths, 100) as batches:
        keys = pa.Table.from_batches(list(batches)).column("o_orderkey").to_pylist()
    everything = pq.read_table(next(iter(paths[0].glob("data-*/*.parquet")))).column("o_orderkey").to_pylist()
    assert keys == sorted(everything)[:100]


@pytest.mark.parametrize("suffix", ["", ".zst", ".gz", ".bz2", ".xz"])
def test_source_discovery_without_a_manifest_finds_every_codec(tmp_path, suffix):
    from benchbox.utils.datagen_manifest import resolve_table_source

    (tmp_path / "orders.tbl.bak").write_bytes(b"")
    (tmp_path / "orders_stage.tbl").write_bytes(b"")
    assert resolve_table_source(tmp_path, "orders") is None
    single = tmp_path / f"orders.tbl{suffix}"
    single.write_bytes(b"")
    assert resolve_table_source(tmp_path, "orders") == ("tbl", [single])
    shards = [tmp_path / f"orders.tbl.{part}{suffix}" for part in (1, 2)]
    for shard in shards:
        shard.write_bytes(b"")
    assert resolve_table_source(tmp_path, "orders") == ("tbl", shards)


@pytest.mark.parametrize("limit", [1, 70_000, 1_000_000])
def test_top_n_is_bounded_and_ordered_across_files(tmp_path, limit):
    from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator
    from benchbox.utils.datagen_manifest import iter_table_source_batches

    keys = [(value * 7919) % 200_003 for value in range(200_003)]
    paths = [tmp_path / "a.parquet", tmp_path / "b.parquet"]
    pq.write_table(pa.table({"k": keys[:120_000], "file": [0] * 120_000}), paths[0])
    pq.write_table(pa.table({"k": keys[120_000:] + [None], "file": [1] * 80_004}), paths[1])
    batches = list(WritePrimitivesDataGenerator._iter_top_n(iter_table_source_batches("parquet", paths), ("k",), limit))
    actual = pa.Table.from_batches(batches).column("k").to_pylist()
    assert actual == [*range(200_003), None][:limit]
    assert max(batch.num_rows for batch in batches) <= 65_536


def test_staging_manifest_records_measured_capped_row_count(tmp_path):
    from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator

    pq.write_table(pa.table({"o_orderkey": [1, 2, 3, 4, 5]}), tmp_path / "orders.parquet")
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    staged = generator._write_staging_file_from_arrow_source(
        "orders_stage.tbl", "orders", "parquet", [tmp_path / "orders.parquet"], limit=3
    )
    generator._write_manifest({"orders_stage": staged})
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["tables"]["orders_stage"]["formats"]["tbl"][0]["row_count"] == 3


def test_tpcds_generate_tables_refuses_verified_part_set_before_touching_disk(tmp_path, monkeypatch):
    from benchbox.core.part_guard import PartSetError

    manifest_path = tmp_path / "_datagen_manifest.json"
    original_manifest = '{"part_set": true}\n'
    manifest_path.write_text(original_manifest, encoding="utf-8")
    monkeypatch.setattr("benchbox.core.tpcds.generator.manager.verified_part_set_in", lambda _dir: {"part_set": True})
    generator = TPCDSDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")

    with pytest.raises(PartSetError):
        generator.generate_tables(["reason"])
    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    assert not (tmp_path / ".generation_in_progress").exists()


def test_subset_organization_validation_preserves_global_layout_settings(tmp_path):
    config = DataOrganizationConfig(sort_columns=[SortColumn("id", SortOrder.DESC)])
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    schemas = {
        "a": {"columns": [{"name": "id", "type": "INTEGER"}]},
        "b": {"columns": [{"name": "id", "type": "INTEGER"}]},
    }
    resolved_a = generator.validate_native_organization(schemas=schemas, tables=["a"])
    assert resolved_a.get_sort_columns_for_table("a") == [SortColumn("id", SortOrder.DESC)]
    resolved_b = generator.validate_native_organization(schemas=schemas, tables=["b"])
    assert resolved_b.get_sort_columns_for_table("b") == [SortColumn("id", SortOrder.DESC)]


def test_read_primitives_loads_organized_parquet_without_tbl_peer(tmp_path):
    import sqlite3

    from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark

    region_pq = tmp_path / "region.parquet"
    pq.write_table(_table_from_rows("region", ROWS), region_pq)
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.tables = {"region": region_pq}
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE region (r_regionkey INTEGER, r_name TEXT, r_comment TEXT)")
        loaded = benchmark._load_table_data(conn, "region", region_pq)
        assert loaded == 4
        assert sorted(conn.execute("SELECT r_regionkey, r_name FROM region").fetchall()) == [
            (1, "B"),
            (2, "A"),
            (2, "A"),
            (3, "B"),
        ]
    finally:
        conn.close()


def test_primitives_stages_organized_parquet_without_duckdb(tmp_path, monkeypatch):
    import sys

    from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator

    pq.write_table(
        pa.table({"o_orderkey": [5, 2, 4, 1, 3], "o_comment": ["e", "b", "d", "a", "c"]}), tmp_path / "orders.parquet"
    )
    monkeypatch.setitem(sys.modules, "duckdb", None)
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    staged = generator._write_staging_file_from_arrow_source(
        "orders_stage.tbl", "orders", "parquet", [tmp_path / "orders.parquet"], limit=3
    )
    assert staged.read_text(encoding="utf-8").splitlines() == ["1|a", "2|b", "3|c"]


def test_datavault_escapes_parquet_field_names_containing_quotes(tmp_path):
    import duckdb

    from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer

    pq.write_table(
        pa.table({'r_"quoted"': pa.array([1, 2], type=pa.int64()), "r_name": pa.array(["A", "B"], type=pa.string())}),
        tmp_path / "region.parquet",
    )
    with duckdb.connect() as conn:
        DataVaultETLTransformer()._load_tpch_tables(conn, tmp_path, ["hub_region"])
        assert conn.execute('SELECT "r_""quoted""", "r_name" FROM region ORDER BY 1').fetchall() == [(1, "A"), (2, "B")]


def test_cloud_staging_path_still_verifies_parquet_layout_hash(tmp_path, monkeypatch):
    from benchbox.utils.cloud_storage import CloudStagingPath

    _install_input(monkeypatch, "region")
    config = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]})
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.7")
    generator.validator.table_expectations.clear()
    generator.generate()

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    generator.output_dir = CloudStagingPath(tmp_path, "s3://bucket/tpch")
    assert generator.manifest_matches_datagen_identity(manifest)
    tampered = {**manifest, "layout_hashes": {"region": "0" * 64}}
    assert not generator.manifest_matches_datagen_identity(tampered)
