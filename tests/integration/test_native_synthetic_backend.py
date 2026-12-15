from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
import zstandard
from click.testing import CliRunner

from benchbox import AMPLab, ClickBench, CoffeeShop, TSBSDevOps
from benchbox.cli.main import cli
from benchbox.core.amplab.benchmark import AMPLabBenchmark
from benchbox.core.clickbench.benchmark import ClickBenchBenchmark
from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark
from benchbox.core.joinorder_synthetic.benchmark import JoinOrderSyntheticBenchmark
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import LifecyclePhases, _validate_manifest_if_present, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.ssb.benchmark import SSBBenchmark
from benchbox.core.tsbs_devops.benchmark import TSBSDevOpsBenchmark
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    NATIVE_SYNTHETIC_BENCHMARKS,
    DatagenBackendError,
    resolve_bound_backend,
    resolve_datagen_backend,
)
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.datagen_version import compute_datagen_identity_hash, resolve_manifest_datagen_hash
from tests.native_parity_inventory import file_stamps, generation_paths

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.data_generation]

DATAGEN_RELEASE = "0.4.2"
GOLDENS: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "golden" / "native_synthetic_hashes.json").read_text(
        encoding="utf-8"
    )
)
BENCHMARK_CLASSES = {
    "coffeeshop": CoffeeShopBenchmark,
    "clickbench": ClickBenchBenchmark,
    "joinorder_synthetic": JoinOrderSyntheticBenchmark,
    "amplab": AMPLabBenchmark,
    "tsbs_devops": TSBSDevOpsBenchmark,
}
GOLDEN_SCALES = [0.01, 0.1]
SUBSET_SELECTIONS = {
    "coffeeshop": (CoffeeShopBenchmark, ["order_lines"]),
    "amplab": (AMPLabBenchmark, ["rankings"]),
    "vector_search": (VectorSearchBenchmark, ["vector_queries"]),
}


def _manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _assert_native_manifest(directory: Path, rows: dict[str, int]) -> dict[str, Any]:
    manifest = _manifest(directory)
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["generator_backend_version"] == DATAGEN_RELEASE
    assert manifest["benchmark_datagen_version"] == 2
    assert manifest["row_counts_source"] == "measured"
    assert {table: entry["formats"]["tbl"][0]["row_count"] for table, entry in manifest["tables"].items()} == rows
    return manifest


@pytest.mark.parametrize("benchmark_name", NATIVE_SYNTHETIC_BENCHMARKS)
@pytest.mark.parametrize("scale", GOLDEN_SCALES)
def test_default_matches_release_goldens(benchmark_name: str, scale: float, tmp_path: Path) -> None:
    golden = GOLDENS[f"{benchmark_name}@{scale}"]
    benchmark = BENCHMARK_CLASSES[benchmark_name](scale_factor=scale, output_dir=tmp_path)
    benchmark.generate_data()
    manifest = _assert_native_manifest(tmp_path, golden["rows"])
    assert dict(benchbox_datagen.row_counts(benchmark_name, scale)) == golden["rows"]
    delimited = generation_paths(tmp_path, manifest, "tbl")
    assert {table: path.name for table, path in delimited.items()} == golden["files"]
    for table, digest in golden["tbl"].items():
        assert _digest(delimited[table]) == digest, table
    if benchmark_name == "tsbs_devops":
        assert manifest["tables"]["cpu"]["formats"]["tbl"][0]["metadata"]["csv_has_header"] is True
    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", benchmark.get_schema()
    )
    parquet = generation_paths(tmp_path, _manifest(tmp_path), "parquet")
    for table, digest in golden["parquet"].items():
        path = parquet[table]
        assert _digest(path) == digest, table
        assert pq.read_metadata(path).num_rows == golden["rows"][table], table


@pytest.mark.parametrize("benchmark_name", NATIVE_SYNTHETIC_BENCHMARKS)
def test_native_default_loads_and_answers_every_query_on_duckdb(benchmark_name: str, tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    result = run_benchmark_lifecycle(
        benchmark_config=BenchmarkConfig(
            name=benchmark_name,
            display_name=benchmark_name,
            scale_factor=0.01,
            options={"power_iterations": 1, "power_warmup_iterations": 0},
        ),
        database_config=DatabaseConfig(type="duckdb", name="duckdb"),
        system_profile=None,
        platform_config={"database_path": str(tmp_path / "run.duckdb"), "force_recreate": True},
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        output_root=str(tmp_path / "data"),
        enable_resource_monitoring=False,
    )
    assert result.total_queries > 0
    assert result.successful_queries == result.total_queries
    assert result.data_generation_hash == compute_datagen_identity_hash(
        benchmark_name, backend=NATIVE_BACKEND_NAME, backend_version=DATAGEN_RELEASE, scale_factor=0.01
    )


def _runner_accepts_cached_data(benchmark: Any, benchmark_name: str) -> bool:
    config = BenchmarkConfig(name=benchmark_name, display_name=benchmark_name, scale_factor=0.01)
    return _validate_manifest_if_present(benchmark, config, quiet=True)[0]


@pytest.mark.parametrize("benchmark_name", NATIVE_SYNTHETIC_BENCHMARKS)
def test_runner_does_not_reuse_data_from_another_backend(benchmark_name: str, tmp_path: Path) -> None:
    cls = BENCHMARK_CLASSES[benchmark_name]
    legacy = cls(scale_factor=0.01, output_dir=tmp_path, datagen_backend="legacy")
    native = cls(scale_factor=0.01, output_dir=tmp_path)
    legacy.generate_data()
    assert _manifest(tmp_path).get("generator_backend", "legacy") == "legacy"
    assert not _runner_accepts_cached_data(native, benchmark_name)
    native.generate_data()
    assert _manifest(tmp_path)["generator_backend"] == NATIVE_BACKEND_NAME
    assert _runner_accepts_cached_data(native, benchmark_name)
    assert not _runner_accepts_cached_data(legacy, benchmark_name)


def test_runner_does_not_reuse_tsbs_data_generated_from_another_seed(tmp_path: Path) -> None:
    TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=7).generate_data()
    assert _runner_accepts_cached_data(
        TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=7), "tsbs_devops"
    )
    other = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=8)
    assert not _runner_accepts_cached_data(other, "tsbs_devops")
    assert not other.data_generator._existing_table_files()


@pytest.mark.parametrize("benchmark_name", NATIVE_SYNTHETIC_BENCHMARKS)
@pytest.mark.parametrize("backend", [None, "native"])
def test_api_compresses_natively_and_decodes_to_the_plain_output(
    benchmark_name: str, backend: str | None, tmp_path: Path
) -> None:
    cls = BENCHMARK_CLASSES[benchmark_name]
    plain = tmp_path / "plain"
    cls(scale_factor=0.01, output_dir=plain, seed=5).generate_data()
    compressed = tmp_path / "compressed"
    cls(
        scale_factor=0.01,
        output_dir=compressed,
        seed=5,
        compress_data=True,
        compression_type="zstd",
        compression_level=4,
        **({"datagen_backend": backend} if backend else {}),
    ).generate_data()
    manifest = _manifest(compressed)
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["compression"] == {"enabled": True, "type": "zstd", "level": 4}
    plain_files = generation_paths(plain, _manifest(plain), "tbl")
    compressed_files = generation_paths(compressed, manifest, "tbl")
    assert {table: path.name for table, path in compressed_files.items()} == {
        table: f"{path.name}.zst" for table, path in plain_files.items()
    }
    decoder = zstandard.ZstdDecompressor()
    for table, path in plain_files.items():
        with compressed_files[table].open("rb") as source:
            assert decoder.stream_reader(source).read() == path.read_bytes()


@pytest.mark.parametrize("benchmark_name", sorted(SUBSET_SELECTIONS))
@pytest.mark.parametrize("explicit", [False, True])
def test_partial_table_selection_generates_only_those_tables_natively(
    benchmark_name: str, explicit: bool, tmp_path: Path
) -> None:
    cls, tables = SUBSET_SELECTIONS[benchmark_name]
    kwargs = {"datagen_backend": "native"} if explicit else {}
    subset = cls(scale_factor=0.01, output_dir=tmp_path / "subset", **kwargs)
    generated = subset.generate_data(tables)
    assert set(generated) == set(tables)
    manifest = _manifest(tmp_path / "subset")
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert set(manifest["tables"]) == set(tables)
    assert resolve_bound_backend(subset).is_native
    assert not _runner_accepts_cached_data(subset, benchmark_name)
    full = cls(scale_factor=0.01, output_dir=tmp_path / "full", **kwargs)
    full_paths = full.generate_data()
    assert _runner_accepts_cached_data(full, benchmark_name)
    for table in tables:
        assert _digest(Path(generated[table])) == _digest(Path(full_paths[table]))


@pytest.mark.parametrize(
    ("cls", "table", "options"),
    [(SSBBenchmark, "lineorder", {}), (VectorSearchBenchmark, "vector_queries", {"dimensions": 64})],
)
def test_parquet_conversion_preserves_table_selection(cls, table: str, options: dict[str, int], tmp_path: Path) -> None:
    subset = cls(scale_factor=0.01, output_dir=tmp_path, **options)
    subset.data_generator.generate_data([table])
    converter = FormatConversionOrchestrator()
    results = converter.convert_benchmark_tables(tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", subset.get_schema())
    assert set(results) == {table}
    assert set(_manifest(tmp_path)["tables"]) == {table}
    subset_paths = generation_paths(tmp_path, _manifest(tmp_path), "parquet")
    assert subset_paths[table].name == f"{table}.parquet"

    full_dir = tmp_path / "full"
    full = cls(scale_factor=0.01, output_dir=full_dir, **options)
    full.data_generator.generate_data()
    all_results = converter.convert_benchmark_tables(
        full_dir / MANIFEST_FILENAME, full_dir, "parquet", full.get_schema()
    )
    assert set(all_results) == set(full.get_schema())
    full_manifest = _manifest(full_dir)
    full_paths = generation_paths(full_dir, full_manifest, "parquet")
    assert _digest(subset_paths[table]) == _digest(full_paths[table])

    stale = _manifest(tmp_path)
    other = next(name for name in all_results if name != table)
    parquet = full_manifest["tables"][other]["formats"]["parquet"]
    parquet[0]["path"] = full_paths[other].relative_to(tmp_path).as_posix()
    stamps = file_stamps(full_paths.values())
    stale["tables"][other] = {"formats": {"parquet": parquet}}
    manifest_path = tmp_path / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(stale), encoding="utf-8")
    converted = converter.convert_benchmark_tables(manifest_path, tmp_path, "parquet", subset.get_schema())
    assert set(converted) == {table}
    assert set(generation_paths(tmp_path, _manifest(tmp_path), "parquet")) == {table}
    assert file_stamps(full_paths.values()) == stamps


def test_top_level_apis_accept_the_backend_choice(tmp_path: Path) -> None:
    for name, cls, scale in (
        ("coffeeshop", CoffeeShop, 0.01),
        ("clickbench", ClickBench, 0.01),
        ("amplab", AMPLab, 0.01),
        ("tsbs_devops", TSBSDevOps, 0.01),
    ):
        default_dir, legacy_dir = tmp_path / name / "default", tmp_path / name / "legacy"
        cls(scale_factor=scale, output_dir=default_dir).generate_data()
        assert _manifest(default_dir)["generator_backend"] == NATIVE_BACKEND_NAME
        cls(scale_factor=scale, output_dir=legacy_dir, datagen_backend="legacy").generate_data()
        assert _manifest(legacy_dir).get("generator_backend", "legacy") == "legacy"


def _tsbs_rows(manifest: dict[str, Any]) -> dict[str, int]:
    return {table: entry["formats"]["tbl"][0]["row_count"] for table, entry in manifest["tables"].items()}


TSBS_NATIVE_OVERRIDES = {
    "num_hosts": ({"num_hosts": 12, "duration_days": 1, "interval_seconds": 3600}, 12, 24),
    "duration_days": ({"duration_days": 1}, 10, 8_640),
    "interval_seconds": ({"duration_days": 1, "interval_seconds": 3600}, 10, 24),
    "all_three": ({"num_hosts": 3, "duration_days": 3, "interval_seconds": 1800}, 3, 144),
}


@pytest.mark.parametrize("override", TSBS_NATIVE_OVERRIDES)
def test_tsbs_overrides_generate_natively_and_keep_queries_in_step(override: str, tmp_path: Path) -> None:
    options, hosts, timestamps = TSBS_NATIVE_OVERRIDES[override]
    for kwargs in ({}, {"datagen_backend": "native"}):
        directory = tmp_path / ("explicit" if kwargs else "default")
        benchmark = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=directory, **options, **kwargs)
        benchmark.generate_data()
        manifest = _manifest(directory)
        assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
        assert manifest["native_options"] == benchmark.data_generator.native_options
        assert _tsbs_rows(manifest) == {
            "tags": hosts,
            "cpu": hosts * timestamps,
            "mem": hosts * timestamps,
            "disk": 2 * hosts * timestamps,
            "net": 2 * hosts * timestamps,
        }
        assert benchmark.query_manager.num_hosts == hosts
        assert benchmark.query_manager.duration_days == benchmark.duration_days
        assert benchmark.data_generator.manifest_matches_datagen_identity(manifest)
    assert resolve_datagen_backend("tsbs_devops", scale_factor=0.01, benchmark_options=options).backend == "native"


@pytest.mark.parametrize(
    "start_time",
    [
        datetime(2024, 2, 1, 6),
        datetime(2024, 2, 1, 6, 0, 0, 750_000),
        datetime.fromisoformat("2024-02-01T06:00:00+05:00"),
    ],
)
def test_tsbs_start_time_generates_natively_as_wall_clock_seconds(start_time: datetime, tmp_path: Path) -> None:
    options = {"start_time": start_time, "duration_days": 1, "interval_seconds": 3600}
    for kwargs in ({}, {"datagen_backend": "native"}):
        directory = tmp_path / ("explicit" if kwargs else "default")
        benchmark = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=directory, **options, **kwargs)
        benchmark.generate_data()
        manifest = _manifest(directory)
        assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
        assert manifest["native_options"] == {
            "duration_days": 1,
            "interval_seconds": 3600,
            "start_time": "2024-02-01T06:00:00",
        }
        cpu = generation_paths(directory, manifest, "tbl")["cpu"]
        times = [line.split(",")[0] for line in cpu.read_text(encoding="utf-8").splitlines()[1:]]
        assert times[0] == "2024-02-01 06:00:00"
        assert times[-1] == "2024-02-02 05:00:00"
        assert benchmark.query_manager.start_time == start_time
        assert benchmark.data_generator.manifest_matches_datagen_identity(manifest)
    assert resolve_datagen_backend("tsbs_devops", scale_factor=0.01, benchmark_options=options).backend == "native"


def test_tsbs_default_start_time_is_not_recorded_and_other_start_times_change_identity(tmp_path: Path) -> None:
    default = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path / "a", start_time=datetime(2024, 1, 1))
    default.generate_data()
    assert "native_options" not in _manifest(tmp_path / "a")
    later = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path / "a", start_time=datetime(2024, 1, 2))
    assert not later.data_generator.manifest_matches_datagen_identity(_manifest(tmp_path / "a"))


def test_tsbs_zero_interval_means_the_default_interval(tmp_path: Path) -> None:
    benchmark = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path, interval_seconds=0)
    assert benchmark.interval_seconds == 10
    benchmark.generate_data()
    manifest = _manifest(tmp_path)
    assert "native_options" not in manifest
    assert _tsbs_rows(manifest)["cpu"] == 172_800


def test_tsbs_changed_overrides_regenerate_cached_data_with_distinct_identity(tmp_path: Path) -> None:
    default = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path)
    default.generate_data()
    default_identity = resolve_manifest_datagen_hash(_manifest(tmp_path), table_format="tbl")
    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", default.get_schema()
    )
    default_manifest = _manifest(tmp_path)
    default_parquet_identity = resolve_manifest_datagen_hash(default_manifest, table_format="parquet")
    default_paths = generation_paths(tmp_path, default_manifest, "parquet")
    stamps = file_stamps(default_paths.values())
    smaller = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=tmp_path, duration_days=1, interval_seconds=3600)
    assert not smaller.data_generator.manifest_matches_datagen_identity(_manifest(tmp_path))
    smaller.generate_data()
    manifest = _manifest(tmp_path)
    assert _tsbs_rows(manifest)["cpu"] == 240
    assert resolve_manifest_datagen_hash(manifest, table_format="tbl") != default_identity
    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", smaller.get_schema()
    )
    manifest = _manifest(tmp_path)
    parquet = generation_paths(tmp_path, manifest, "parquet")
    assert pq.read_metadata(parquet["cpu"]).num_rows == 240
    assert pq.read_metadata(parquet["tags"]).num_rows == 10
    assert file_stamps(default_paths.values()) == stamps
    assert resolve_manifest_datagen_hash(manifest, table_format="parquet") != default_parquet_identity
    assert not default.data_generator.manifest_matches_datagen_identity(manifest)


def test_tsbs_native_data_follows_the_requested_seed_through_parquet_conversion(tmp_path: Path) -> None:
    digests = {}
    identities = {}
    for seed in (7, 8):
        directory = tmp_path / str(seed)
        benchmark = TSBSDevOpsBenchmark(scale_factor=0.01, output_dir=directory, seed=seed)
        benchmark.generate_data()
        manifest = _manifest(directory)
        assert manifest["native_seed"] == seed
        cpu = generation_paths(directory, manifest, "tbl")["cpu"]
        digests[seed] = _digest(cpu)
        source_identity = resolve_manifest_datagen_hash(manifest, table_format="tbl")
        FormatConversionOrchestrator().convert_benchmark_tables(
            directory / MANIFEST_FILENAME, directory, "parquet", benchmark.get_schema()
        )
        manifest = _manifest(directory)
        identities[seed] = (source_identity, resolve_manifest_datagen_hash(manifest, table_format="parquet"))
        parquet = generation_paths(directory, manifest, "parquet")["cpu"]
        assert pq.read_metadata(parquet).num_rows == 172_800
        parquet_user = pq.read_table(parquet, columns=["usage_user"]).column(0).to_pylist()[:50]
        with cpu.open(encoding="utf-8") as stream:
            next(stream)
            csv_user = [float(line.split(",")[2]) for line, _ in zip(stream, range(50), strict=False)]
        assert parquet_user == csv_user
    assert digests[7] != digests[8]
    assert identities[7][0] != identities[8][0]
    assert identities[7][1] != identities[8][1]


def test_cli_default_and_legacy_use_separate_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    runner = CliRunner()
    for benchmark in NATIVE_SYNTHETIC_BENCHMARKS:
        args = ["--benchmark", benchmark, "--scale", "0.01"]
        default = runner.invoke(cli, ["datagen", *args], catch_exceptions=False)
        assert default.exit_code == 0, default.output
        legacy = runner.invoke(cli, ["datagen", *args, "--datagen-backend", "legacy"], catch_exceptions=False)
        assert legacy.exit_code == 0, legacy.output
        manifests = list((tmp_path / "datagen").glob(f"{benchmark}*/{MANIFEST_FILENAME}"))
        backends = {_manifest(path.parent).get("generator_backend", "legacy") for path in manifests}
        assert backends == {NATIVE_BACKEND_NAME, "legacy"}, benchmark
