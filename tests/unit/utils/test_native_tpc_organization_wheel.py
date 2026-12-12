from __future__ import annotations

import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.read_primitives.generator import ReadPrimitivesDataGenerator
from benchbox.core.runner.runner import _manifest_identity_matches
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import ORGANIZED_PARQUET_WRITER, bind_datagen_backend

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("name", ["tpch", "tpch_skew"])
def test_public_native_inventory_survives_conversion_and_reuse(tmp_path: Path, name: str):
    pytest.importorskip("benchbox_datagen")
    from benchbox.core.runner.runner import (
        LifecyclePhases,
        ValidationOptions,
        _ensure_data_generated,
        _run_data_generation_phase,
    )
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.platforms.base.data_loading import DataSourceResolver
    from benchbox.tpch import TPCH
    from benchbox.tpch_skew import TPCHSkew

    cls = TPCH if name == "tpch" else TPCHSkew
    config = BenchmarkConfig(name=name, display_name=name, scale_factor=0.01, options={"table_format": "parquet"})
    for fresh in (True, False):
        benchmark = cls(scale_factor=0.01, output_dir=tmp_path, parallel=2)
        bind_datagen_backend(benchmark, "native", None)
        _, generated, reused = _run_data_generation_phase(
            benchmark,
            config,
            LifecyclePhases(generate=fresh),
            ValidationOptions(),
            None,
            None,
            [],
            platform_name="duckdb",
        )
        assert (generated, reused) == (fresh, not fresh)
        source = DataSourceResolver(platform_name="duckdb").resolve(benchmark, tmp_path)
        assert source is not None
        assert source.table_formats["orders"] == "parquet"
        assert source.tables["orders"] == [benchmark.tables["orders"]]
        assert pq.read_metadata(benchmark.tables["orders"]).num_rows == 15_000

        if not fresh:
            config.options = {"no_regenerate": True}
            assert _ensure_data_generated(benchmark, config, platform_name="duckdb") == (False, True)
            orders = benchmark.tables["orders"]
            assert isinstance(orders, list)
            assert [path.name for path in orders] == ["orders.tbl.1", "orders.tbl.2"]


def test_duckdb_default_keeps_explicit_native_organization(tmp_path: Path):
    pytest.importorskip("benchbox_datagen")
    from benchbox.core.runner.runner import _ensure_data_generated
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.tpch import TPCH

    layout = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]})
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01)
    for fresh in (True, False):
        benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path, parallel=2, data_organization=layout)
        bind_datagen_backend(benchmark, "native", None)
        assert _ensure_data_generated(benchmark, config, platform_name="duckdb") == (fresh, not fresh)
        assert pq.read_table(benchmark.tables["region"]).column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]
        orders = benchmark.tables["orders"]
        assert isinstance(orders, list)
        assert [path.name for path in orders] == ["orders.tbl.1", "orders.tbl.2"]


def test_native_staging_uses_recorded_raw_files_after_organized_cache_reuse(tmp_path: Path):
    pytest.importorskip("benchbox_datagen")
    from benchbox.core.exceptions import NativeStagingSourceError
    from benchbox.core.tpch.generator import TPCHDataGenerator
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

    gen = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path).data_generator
    bound = BoundDatagenBackend("native")
    gen.tpch_generator.datagen_binding = bound
    layout = DataOrganizationConfig(
        table_configs={
            table: [SortColumn(column)]
            for table, column in {
                "orders": "o_orderkey",
                "lineitem": "l_orderkey",
                "part": "p_partkey",
                "partsupp": "ps_partkey",
                "supplier": "s_suppkey",
                "customer": "c_custkey",
            }.items()
        }
    )
    source = TPCHDataGenerator(scale_factor=0.01, output_dir=gen.source_dir, parallel=3, data_organization=layout)
    source.datagen_binding = bound
    first = source.generate()
    raw_orders = gen.source_dir / "orders.tbl.1"
    before = raw_orders.stat().st_mtime_ns

    source.parallel = 1
    gen.tpch_generator = source
    assert source.generate() == first
    assert raw_orders.stat().st_mtime_ns == before
    staged = gen._generate_staging_table_files()["orders_stage"]
    with raw_orders.open("rb") as raw, staged.open("rb") as stage:
        assert stage.readline() == raw.readline().rstrip(b"|\r\n") + b"\n"

    (gen.source_dir / "orders.tbl.3").unlink()
    with pytest.raises(NativeStagingSourceError, match="orders"):
        gen._staging_sources("orders")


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
