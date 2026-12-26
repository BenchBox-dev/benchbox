from __future__ import annotations

import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.read_primitives.generator import ReadPrimitivesDataGenerator
from benchbox.core.runner.runner import _manifest_identity_matches
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import bind_datagen_backend

EXPECTED_PARQUET_WRITER = "benchbox-datagen-0"

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_full_tpcds_run_organizes_one_table_and_generates_the_rest(tmp_path):
    from benchbox.core.tpcds.generator import TPCDSDataGenerator
    from benchbox.utils.datagen_backend import DatagenBackendError

    config = DataOrganizationConfig(table_configs={"reason": [SortColumn("r_reason_sk", SortOrder.DESC)]})
    generator = TPCDSDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", "0.4.9")
    tables = generator.generate()

    assert len(tables) == 24
    assert "dbgen_version" not in tables
    keys = pq.read_table(tables["reason"][0]).column("r_reason_sk").to_pylist()
    assert keys == sorted(keys, reverse=True)
    manifest = (tmp_path / "_datagen_manifest.json").read_bytes()
    with pytest.raises(DatagenBackendError, match="does not generate dbgen_version"):
        generator.generate_tables(["dbgen_version"])
    assert generator.generate_tables([]) == {}
    assert (tmp_path / "_datagen_manifest.json").read_bytes() == manifest


def test_read_primitives_native_organization_writes_parquet_without_orphan_delimited(monkeypatch, tmp_path: Path):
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
    assert not (tmp_path / "region.tbl").exists()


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
    assert derived_entry["metadata"]["parquet_writer"] == EXPECTED_PARQUET_WRITER
    assert not (source_dir / "orders.tbl").exists()
    staged_lines = paths["orders_stage"].read_bytes().splitlines()
    keys = pq.read_table(paths["orders"], columns=["o_orderkey"]).column(0).to_pylist()
    assert keys == sorted(keys, reverse=True)
    assert [int(row.split(b"|", 1)[0]) for row in staged_lines] == sorted(keys)
    config = BenchmarkConfig(name=benchmark_name, display_name=benchmark_name, scale_factor=0.01)
    assert _validate_manifest_if_present(benchmark, config)[0]

    next_benchmark, _ = create(None)
    assert not _validate_manifest_if_present(next_benchmark, config)[0]
    next_benchmark.generate_data()
    next_paths = next_benchmark.tables
    next_source = read_source_manifest(source_dir)
    assert "data_organization" not in next_source
    assert next_paths["orders"] == source_dir / "orders.tbl"
    assert len(next_paths["orders"].read_bytes().splitlines()) == len(keys)
    assert _validate_manifest_if_present(next_benchmark, config)[0]
    assert foreign_orders.read_bytes() == b"existing user file\n"


def test_native_datavault_refreshes_organized_source_without_rewriting_vault(tmp_path):
    from benchbox.core.datavault.benchmark import DataVaultBenchmark
    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig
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
    assert not (source_dir / "region.tbl").exists()
    region = outputs["hub_region"].read_bytes()
    assert len(region.splitlines()) == 5
    vault_manifest = read_source_manifest(output_dir)
    assert vault_manifest["source_provenance"]["generator_backend"] == "benchbox-datagen"
    assert vault_manifest["source_provenance"]["generator_backend_version"] == wheel.__version__
    assert "data_organization" not in vault_manifest["source_provenance"]
    assert organized.manifest_matches_datagen_identity(vault_manifest)
    config = BenchmarkConfig(name="datavault", display_name="Data Vault", scale_factor=0.01)
    assert _validate_manifest_if_present(organized, config)[0]
    old = {key: value for key, value in vault_manifest.items() if key != "source_provenance"}
    assert not organized.manifest_matches_datagen_identity(old)

    plain = create(None)
    assert not plain.manifest_matches_datagen_identity(vault_manifest)
    assert plain.generate_data() == outputs
    assert "data_organization" not in read_source_manifest(source_dir)
    assert (source_dir / "region.tbl").is_file()
    assert outputs["hub_region"].read_bytes() == region
    next_manifest = read_source_manifest(output_dir)
    assert next_manifest["load_timestamp"] == vault_manifest["load_timestamp"]
    assert plain.manifest_matches_datagen_identity(next_manifest)
    assert resolve_manifest_datagen_hash(next_manifest) == resolve_manifest_datagen_hash(vault_manifest)


def _zorder_2d_key(a: int, b: int) -> int:
    x = (a ^ (1 << 63)) & ((1 << 64) - 1)
    y = (b ^ (1 << 63)) & ((1 << 64) - 1)
    out = 0
    for bit in range(63, -1, -1):
        out = (out << 2) | (((y >> bit) & 1) << 1) | ((x >> bit) & 1)
    return out


def _hilbert_2d_key(a: int, b: int) -> int:
    x = [(a ^ (1 << 63)) & ((1 << 64) - 1), (b ^ (1 << 63)) & ((1 << 64) - 1)]
    q = 1 << 63
    while q > 1:
        p = q - 1
        for i in range(2):
            if x[i] & q:
                x[0] ^= p
            else:
                t = (x[0] ^ x[i]) & p
                x[0] ^= t
                x[i] ^= t
        q >>= 1
    x[1] ^= x[0]
    t = 0
    q = 1 << 63
    while q > 1:
        if x[1] & q:
            t ^= q - 1
        q >>= 1
    x[0] ^= t
    x[1] ^= t
    out = 0
    for bit in range(63, -1, -1):
        out = (out << 2) | (((x[0] >> bit) & 1) << 1) | ((x[1] >> bit) & 1)
    return out


def test_native_wheel_executes_distinct_zorder_and_hilbert_clustering(tmp_path: Path):
    from collections import Counter

    from benchbox.utils.native_datagen import (
        NativeLibraryRequest,
        write_native_organized_tables,
        write_native_tables,
    )

    pytest.importorskip("benchbox_datagen")
    plain_gen = write_native_tables(
        NativeLibraryRequest("tpch", 0.01, table_format="parquet"), tmp_path / "plain", tables=["orders"]
    )
    plain_table = pq.read_table(plain_gen.files["orders"].path)
    plain_rows = Counter(tuple(row.values()) for row in plain_table.to_pylist())
    plain_pairs = list(
        zip(
            plain_table.column("o_custkey").to_pylist(),
            plain_table.column("o_orderkey").to_pylist(),
            strict=True,
        )
    )
    expected_zorder = [
        orderkey for _, orderkey in sorted(plain_pairs, key=lambda pair: (_zorder_2d_key(pair[0], pair[1]), pair[1]))
    ]
    expected_hilbert = [
        orderkey for _, orderkey in sorted(plain_pairs, key=lambda pair: (_hilbert_2d_key(pair[0], pair[1]), pair[1]))
    ]
    assert expected_zorder != expected_hilbert

    for method, expected_order in (("z_order", expected_zorder), ("hilbert", expected_hilbert)):
        config = DataOrganizationConfig(
            table_cluster_configs={"orders": ["o_custkey", "o_orderkey"]},
            clustering_method=method,
            compression="none",
            row_group_size=500,
        )
        out_dir = tmp_path / method
        out_dir.mkdir()
        generation, paths = write_native_organized_tables(
            NativeLibraryRequest("tpch", 0.01), out_dir, config=config, all_tables=["orders"], organization_dir=out_dir
        )
        path = paths["orders"]
        assert isinstance(path, Path)
        assert path.is_file()
        assert generation.files["orders"].layout_hash is not None
        table = pq.read_table(path)
        assert table.num_rows == 15000
        assert pq.read_metadata(path).num_row_groups == 30
        assert Counter(tuple(row.values()) for row in table.to_pylist()) == plain_rows
        assert table.column("o_orderkey").to_pylist() == expected_order
