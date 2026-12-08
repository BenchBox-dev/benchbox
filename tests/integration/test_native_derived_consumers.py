from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark
from benchbox.core.datavault.benchmark import DataVaultBenchmark
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.runner.runner import _attach_datagen_version
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark
from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.utils.compression import CompressionManager
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, resolve_bound_backend
from benchbox.utils.native_datagen import bind_datagen_backend

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.data_generation,
]

SCALE = 0.01
DATA_SUFFIXES = {".tbl", ".dat", ".csv"}
UNCOMPARED_FILES = {"dbgen_version.dat"}


@dataclass(frozen=True)
class Consumer:
    name: str
    build: Callable[..., Any]
    source_directory: str
    manifest_benchmarks: frozenset[str]


CONSUMERS = [
    Consumer(
        "tpchavoc",
        lambda root, **kwargs: TPCHavocBenchmark(scale_factor=SCALE, output_dir=root / "tpch_sf001", **kwargs),
        "tpch_sf001",
        frozenset({"tpch"}),
    ),
    Consumer(
        "read_primitives",
        lambda root, **kwargs: ReadPrimitivesBenchmark(scale_factor=SCALE, output_dir=root / "tpch_sf001", **kwargs),
        "tpch_sf001",
        frozenset({"tpch"}),
    ),
    Consumer(
        "write_primitives",
        lambda root, **kwargs: WritePrimitivesBenchmark(scale_factor=SCALE, output_dir=root / "tpch_sf001", **kwargs),
        "tpch_sf001",
        frozenset({"write_primitives"}),
    ),
    Consumer(
        "transaction_primitives",
        lambda root, **kwargs: TransactionPrimitivesBenchmark(
            scale_factor=SCALE, output_dir=root / "tpch_sf001", **kwargs
        ),
        "tpch_sf001",
        frozenset({"transaction_primitives"}),
    ),
    Consumer(
        "ai_primitives",
        lambda root, **kwargs: AIPrimitivesBenchmark(scale_factor=SCALE, output_dir=root / "tpch_sf001", **kwargs),
        "tpch_sf001",
        frozenset({"tpch"}),
    ),
    Consumer(
        "datavault",
        lambda root, **kwargs: DataVaultBenchmark(scale_factor=SCALE, output_dir=root / "datavault_sf001", **kwargs),
        "tpch_sf001",
        frozenset({"tpch", "datavault"}),
    ),
    Consumer(
        "tpcds_obt",
        lambda root, **kwargs: TPCDSOBTBenchmark(
            scale_factor=SCALE, output_dir=root / "tpcds_obt_sf001", tpcds_source_dir=root / "tpcds_sf001", **kwargs
        ),
        "tpcds_sf001",
        frozenset({"tpcds", "tpcds_obt"}),
    ),
]


def manifests(directory: Path) -> dict[str, dict[str, Any]]:
    return {
        json.loads(path.read_text(encoding="utf-8"))["benchmark"]: json.loads(path.read_text(encoding="utf-8"))
        for path in directory.rglob("_datagen_manifest.json")
    }


def source_digests(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.iterdir())
        if path.is_file() and path.suffix in DATA_SUFFIXES and path.name not in UNCOMPARED_FILES
    }


def generate(consumer: Consumer, root: Path, *, legacy: bool) -> Any:
    benchmark = consumer.build(root)
    if legacy:
        bind_datagen_backend(benchmark, "legacy", None)
    benchmark.generate_data()
    return benchmark


@pytest.mark.parametrize("consumer", CONSUMERS, ids=lambda consumer: consumer.name)
def test_default_binds_native_and_writes_data_identical_to_explicit_legacy(consumer: Consumer, tmp_path: Path) -> None:
    default_root = tmp_path / "default"
    legacy_root = tmp_path / "legacy"

    default = consumer.build(default_root)
    assert resolve_bound_backend(default).is_native
    default.generate_data()

    legacy = consumer.build(legacy_root)
    bind_datagen_backend(legacy, "legacy", None)
    assert resolve_bound_backend(legacy).name == "legacy"
    legacy.generate_data()

    default_manifests = manifests(default_root)
    legacy_manifests = manifests(legacy_root)
    separated_source = consumer.name in {"write_primitives", "transaction_primitives"}
    expected_native_manifests = (
        consumer.manifest_benchmarks | {"tpch"} if separated_source else consumer.manifest_benchmarks
    )
    assert set(default_manifests) == expected_native_manifests
    assert set(legacy_manifests) == consumer.manifest_benchmarks
    for manifest in default_manifests.values():
        assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
        assert manifest["generator_backend_version"] == str(benchbox_datagen.__version__)
    for manifest in legacy_manifests.values():
        assert manifest.get("generator_backend") in (None, "legacy")

    native_data = source_digests(default_root / consumer.source_directory)
    if separated_source:
        native_data.update(source_digests(default.data_generator.source_dir))
    legacy_data = source_digests(legacy_root / consumer.source_directory)
    assert native_data
    assert native_data == legacy_data


@pytest.mark.parametrize("consumer", CONSUMERS, ids=lambda consumer: consumer.name)
def test_derived_consumer_generates_and_reads_legacy_compressed_sources(consumer: Consumer, tmp_path: Path) -> None:
    benchmark = consumer.build(tmp_path, compress_data=True, compression_type="zstd")
    benchmark.generate_data()
    assert benchmark.tables
    source = tmp_path / consumer.source_directory
    manifest = json.loads((source / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("generator_backend") in (None, "legacy")
    assert manifest["compression"]["type"] == "zstd"

    compressor = CompressionManager().get_compressor("zstd")
    fact = "store_sales.dat" if consumer.name == "tpcds_obt" else "lineitem.tbl"
    with compressor.open_for_read(source / f"{fact}.zst", "rt") as stream:
        assert "|" in stream.readline()
    assert not (source / fact).exists()


def test_obt_reuses_materialized_output_after_source_compression_changes(tmp_path: Path) -> None:
    output_dir = tmp_path / "obt"
    source_dir = tmp_path / "source"
    zstd = TPCDSOBTBenchmark(
        scale_factor=SCALE,
        output_dir=output_dir,
        tpcds_source_dir=source_dir,
        compress_data=True,
        compression_type="zstd",
    )
    table_path = Path(zstd.generate_data()["table"])
    before = table_path.stat().st_mtime_ns
    source_dir.rename(tmp_path / "moved-source")

    gzip = TPCDSOBTBenchmark(
        scale_factor=SCALE,
        output_dir=output_dir,
        tpcds_source_dir=source_dir,
        compress_data=True,
        compression_type="gzip",
    )
    assert gzip.generate_data()["table"] == table_path
    assert table_path.stat().st_mtime_ns == before
    assert not source_dir.exists()


def test_tpchavoc_queries_match_legacy_qgen(tmp_path: Path) -> None:
    default = TPCHavocBenchmark(scale_factor=SCALE, output_dir=tmp_path / "default")
    legacy = TPCHavocBenchmark(scale_factor=SCALE, output_dir=tmp_path / "legacy")
    bind_datagen_backend(legacy, "legacy", None)
    assert default.query_manager.uses_native_datagen
    assert not legacy.query_manager.uses_native_datagen
    for query_id in range(1, 23):
        assert default.query_manager.get_query(query_id, seed=7, scale_factor=SCALE) == legacy.query_manager.get_query(
            query_id, seed=7, scale_factor=SCALE
        )
    assert default.query_manager.query_generator_provenance() is not None
    assert legacy.query_manager.query_generator_provenance() is None


def test_tpcds_obt_queries_match_legacy_dsqgen(tmp_path: Path) -> None:
    default = TPCDSOBTBenchmark(scale_factor=SCALE, output_dir=tmp_path / "default")
    legacy = TPCDSOBTBenchmark(scale_factor=SCALE, output_dir=tmp_path / "legacy")
    bind_datagen_backend(legacy, "legacy", None)
    for query_id in default.query_manager.list_query_ids():
        assert default.query_manager.get_query(query_id, seed=3, scale_factor=SCALE) == legacy.query_manager.get_query(
            query_id, seed=3, scale_factor=SCALE
        )
    assert default.query_manager.drawn_parameters(1, seed=3, scale_factor=SCALE)


def test_datavault_parameters_match_legacy_qgen_and_follow_the_run_seed(tmp_path: Path) -> None:
    default = DataVaultBenchmark(scale_factor=SCALE, output_dir=tmp_path / "default")
    legacy = DataVaultBenchmark(scale_factor=SCALE, output_dir=tmp_path / "legacy")
    bind_datagen_backend(legacy, "legacy", None)
    seeded = default.query_manager.__class__(seed=11, scale_factor=SCALE)
    other_seed = default.query_manager.__class__(seed=12, scale_factor=SCALE)
    for query_id in range(1, 23):
        native_sql, native_parameters = default.query_manager.get_parameterized_query(query_id, stream_id=1)
        legacy_sql, legacy_parameters = legacy.query_manager.get_parameterized_query(query_id, stream_id=1)
        assert native_parameters.as_dict() == legacy_parameters.as_dict()
        assert native_sql == legacy_sql
        assert seeded.get_parameterized_query(query_id)[1].as_dict() == (
            default.query_manager.__class__(seed=11, scale_factor=SCALE).get_parameterized_query(query_id)[1].as_dict()
        )
    assert seeded.get_parameterized_query(1)[1].as_dict() != other_seed.get_parameterized_query(1)[1].as_dict()


def run_result(benchmark: Any) -> Any:
    result = SimpleNamespace(
        data_generation_version=None,
        data_generation_hash=None,
        data_generator_backend=None,
        data_generator_backend_version=None,
        platform="duckdb",
        benchmark_id="tpch",
        scale_factor=SCALE,
    )
    return _attach_datagen_version(result, benchmark, config=SimpleNamespace(options={}))


def test_legacy_binding_reuses_a_byte_identical_native_directory_and_records_what_wrote_it(tmp_path: Path) -> None:
    directory = tmp_path / "tpch_sf001"
    TPCHBenchmark(scale_factor=SCALE, output_dir=directory).generate_data()
    manifest_path = directory / "_datagen_manifest.json"
    before = {path.name: path.stat().st_mtime_ns for path in directory.iterdir() if path.suffix == ".tbl"}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["generator_backend"] == NATIVE_BACKEND_NAME

    legacy = TPCHavocBenchmark(scale_factor=SCALE, output_dir=directory)
    bind_datagen_backend(legacy, "legacy", None)
    legacy.generate_data()

    after = {path.name: path.stat().st_mtime_ns for path in directory.iterdir() if path.suffix == ".tbl"}
    assert after == before
    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert recorded["generator_backend"] == NATIVE_BACKEND_NAME
    result = run_result(legacy)
    assert result.data_generator_backend == NATIVE_BACKEND_NAME
    assert result.data_generator_backend_version == recorded["generator_backend_version"]


def test_legacy_binding_regenerates_a_native_directory_outside_the_byte_identical_scales(tmp_path: Path) -> None:
    scale = 0.02
    directory = tmp_path / "tpch_sf002"
    TPCHBenchmark(scale_factor=scale, output_dir=directory).generate_data()
    manifest_path = directory / "_datagen_manifest.json"
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["generator_backend"] == NATIVE_BACKEND_NAME

    legacy = TPCHavocBenchmark(scale_factor=scale, output_dir=directory)
    bind_datagen_backend(legacy, "legacy", None)
    legacy.generate_data()

    assert json.loads(manifest_path.read_text(encoding="utf-8")).get("generator_backend") in (None, "legacy")
