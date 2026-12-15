from __future__ import annotations

import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.runner.runner import _manifest_identity_matches
from benchbox.utils.datagen_manifest import read_source_manifest
from benchbox.utils.native_datagen import ORGANIZED_PARQUET_WRITER, bind_datagen_backend
from benchbox.utils.table_inventory import table_inventory

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_read_primitives_native_organization_keeps_delimited_inputs(monkeypatch, tmp_path: Path):
    import duckdb

    from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark

    wheel = pytest.importorskip("benchbox_datagen")
    monkeypatch.setenv(
        "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON",
        json.dumps(
            DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]}).to_dict()
        ),
    )
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    bind_datagen_backend(benchmark, "native", wheel.__version__)

    result = benchmark.generate_data(["region"])
    parquet = pq.read_table(result["region"])
    assert parquet.column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]
    source = read_source_manifest(tmp_path)
    raw = table_inventory(tmp_path, source, "region", requested="tbl").value
    parquet_path = table_inventory(tmp_path, source, "region", requested="parquet").value
    assert Path(result["region"]) == parquet_path
    raw_rows = raw.read_text(encoding="utf-8").splitlines()
    assert [int(row.split("|")[0]) for row in raw_rows] == list(range(5))

    (tmp_path / "region.tbl").write_text("9|STALE|not selected|\n")
    with duckdb.connect() as conn:
        benchmark.load_data_to_database(conn, ["region"])
        assert conn.execute("SELECT r_regionkey FROM region ORDER BY 1").fetchall() == [(key,) for key in range(5)]


@pytest.mark.parametrize("benchmark_name", ["write_primitives", "transaction_primitives"])
def test_native_staging_owns_source_manifest_at_custom_root(tmp_path, monkeypatch, benchmark_name):
    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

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
        monkeypatch.setattr(generator, "_check_bulk_load_files_exist", lambda source: True)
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
    raw_source_path = table_inventory(source_dir, source_manifest, "orders", requested="tbl").value
    raw_derived_path = table_inventory(custom_root, derived_manifest, "orders", requested="tbl").value
    assert raw_source_path == raw_derived_path
    raw = raw_source_path.read_bytes()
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
    assert next_paths["orders"] == table_inventory(source_dir, next_source, "orders", requested="tbl").value
    assert next_paths["orders"] != raw_source_path
    assert raw_source_path.read_bytes() == raw
    assert next_paths["orders"].read_bytes() == raw
    assert next_paths["orders_stage"].read_bytes() == staged
    assert _validate_manifest_if_present(next_benchmark, config)[0]
    assert foreign_orders.read_bytes() == b"existing user file\n"


def test_native_datavault_refreshes_organized_source_without_rewriting_vault(tmp_path):
    from benchbox.core.datavault.benchmark import DataVaultBenchmark
    from benchbox.utils.atomic_manifest import atomic_write_manifest
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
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
    source_manifest = read_source_manifest(source_dir)
    parquet = table_inventory(source_dir, source_manifest, "region", requested="parquet").value
    raw_path = table_inventory(source_dir, source_manifest, "region", requested="tbl").value
    assert pq.read_table(parquet).column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]
    raw_input = raw_path.read_bytes()
    region = outputs["hub_region"].read_bytes()
    assert len(region.splitlines()) == len(raw_input.splitlines()) == 5
    vault_manifest = read_source_manifest(output_dir)
    assert vault_manifest["source_provenance"]["generator_backend"] == "benchbox-datagen"
    assert vault_manifest["source_provenance"]["generator_backend_version"] == wheel.__version__
    assert "data_organization" not in vault_manifest["source_provenance"]
    assert vault_manifest["source_raw_paths"]["region"] == [raw_path.relative_to(source_dir).as_posix()]
    assert organized.manifest_matches_datagen_identity(vault_manifest)
    old = {key: value for key, value in vault_manifest.items() if key != "source_provenance"}
    assert not organized.manifest_matches_datagen_identity(old)

    plain = create(None)
    assert not plain.manifest_matches_datagen_identity(vault_manifest)
    assert plain.generate_data() == outputs
    next_source = read_source_manifest(source_dir)
    assert "data_organization" not in next_source
    next_raw_path = table_inventory(source_dir, next_source, "region", requested="tbl").value
    assert next_raw_path != raw_path
    assert next_raw_path.read_bytes() == raw_input
    assert raw_path.read_bytes() == raw_input
    assert outputs["hub_region"].read_bytes() == region
    next_manifest = read_source_manifest(output_dir)
    assert next_manifest["load_timestamp"] == vault_manifest["load_timestamp"]
    assert next_manifest["source_raw_paths"] == vault_manifest["source_raw_paths"]
    assert plain.manifest_matches_datagen_identity(next_manifest)
    assert resolve_manifest_datagen_hash(next_manifest) == resolve_manifest_datagen_hash(vault_manifest)

    changed_path = source_dir / ".benchbox-generation-changed" / next_raw_path.name
    changed_path.parent.mkdir()
    changed_path.write_bytes(bytes([raw_input[0] ^ 1]) + raw_input[1:])
    next_source["tables"]["region"]["formats"]["tbl"][0]["path"] = changed_path.relative_to(source_dir).as_posix()
    atomic_write_manifest(source_dir / MANIFEST_FILENAME, json.dumps(next_source))
    assert not plain.manifest_matches_datagen_identity(next_manifest)
