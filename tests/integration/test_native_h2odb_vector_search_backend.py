from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from benchbox import H2ODB, VectorSearch
from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.main import cli
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.compression import CompressionManager
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError, resolve_datagen_backend
from benchbox.utils.datagen_contract import recorded_output_stamp, registry_output_stamp
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from tests.native_contract_stub import assert_manifest_records_registry_contract

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.data_generation]

H2ODB_ROWS = {0.01: 100_000, 0.1: 1_000_000, 1.0: 10_000_000, 10.0: 100_000_000}
VECTOR_SCALES = (0.01, 0.1, 1.0, 10.0)
EXTENSIONS = {
    "tbl": {"h2odb": "tbl", "vector_search": "csv"},
    "parquet": {"h2odb": "parquet", "vector_search": "parquet"},
}

GOLDENS: dict[tuple[str, float], dict[str, dict[str, str]]] = {
    ("h2odb", 0.01): {
        "tbl": {
            "trips": "b7b87c6d432f312682ab4894c90f144dd9df2a1706d6f1d54cab8ea35a191964",
        },
        "parquet": {
            "trips": "bfad12e6bae237c27658c0ac99e82f38fad7972f93219d23a6ced927b786cf42",
        },
    },
    ("h2odb", 0.1): {
        "tbl": {
            "trips": "dfc69518bb3e8d71ab7cf2bfe0a7b6b0a90b7538121c6d80cbfd1505bff02c50",
        },
        "parquet": {
            "trips": "e43b000ff50f08db1a954e9a1ecca05b3602b87fe294d0ccaf33e807d24ad91e",
        },
    },
    ("vector_search_16", 0.01): {
        "tbl": {
            "vectors": "3bee8702b7a9b7db76be2b6aeaedc241c77d37178bd8100e745f09d0d8b6db32",
            "vector_queries": "2e69cae7296ac80e066a86f4d2259e6c92daadf2178ca0b6389874b0d0e62172",
        },
        "parquet": {
            "vectors": "342c39ad9de8e57d4c68c093c0b88699b21faa4264d8a4862b8e7595b62339e8",
            "vector_queries": "8c099d6ee38093d9819083176b57622ecb7a6394f133ec401da142d16b3e45df",
        },
    },
    ("vector_search_16", 0.1): {
        "tbl": {
            "vectors": "3e42bd1fb24876375802d08bd243ac963dbae032e619d8575c3a80d97362cf88",
            "vector_queries": "2e69cae7296ac80e066a86f4d2259e6c92daadf2178ca0b6389874b0d0e62172",
        },
        "parquet": {
            "vectors": "6c3cc675264ca416ba1d208124f0719b87178dde556265fd064025c39cc94972",
            "vector_queries": "8c099d6ee38093d9819083176b57622ecb7a6394f133ec401da142d16b3e45df",
        },
    },
    ("vector_search_128", 0.01): {
        "tbl": {
            "vectors": "4c6aa0f0fe110dc7823ac89ca2afc44e3b92181c394615f67ef3fccf9e6cd092",
            "vector_queries": "19e7f8e71bad82c199225f5e29ba80b72a11190c0c1b82fa446aba9636a8a5ec",
        },
        "parquet": {
            "vectors": "443c1e1a59e845b80725c862de2401a8c4455dea8f5fdbee983a9018db422516",
            "vector_queries": "a574b8ec2878777985c6f8e0b82960511b668da1ce169bad427ff899f400fc3f",
        },
    },
    ("vector_search_128", 0.1): {
        "tbl": {
            "vectors": "3ffa7cdb3aae27858d6de5677401869232fa0a0631228eaf9ac23e6dd6ce36c8",
            "vector_queries": "19e7f8e71bad82c199225f5e29ba80b72a11190c0c1b82fa446aba9636a8a5ec",
        },
        "parquet": {
            "vectors": "a3f988b25286f4713a5147e0ed5fd11878b57bc42b1ca61d3ae849b3e70666f9",
            "vector_queries": "a574b8ec2878777985c6f8e0b82960511b668da1ce169bad427ff899f400fc3f",
        },
    },
}


def _expected_rows(benchmark: str, scale: float, dimensions: int = 128) -> dict[str, int]:
    if benchmark == "h2odb":
        return {"trips": H2ODB_ROWS[scale]}
    return {"vectors": benchbox_datagen.vector_search_vectors(scale, dimensions), "vector_queries": 100}


def _assert_output(
    directory: Path, benchmark: str, golden_key: str, scale: float, fmt: str, dimensions: int = 128
) -> dict:
    manifest = json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert_manifest_records_registry_contract(manifest, benchmark)
    assert manifest["benchmark_datagen_version"] == (3 if benchmark == "vector_search" else 2)
    assert manifest["row_counts_source"] == "measured"
    expected = _expected_rows(benchmark, scale, dimensions)
    recorded = {table: entry["formats"][fmt][0]["row_count"] for table, entry in manifest["tables"].items()}
    assert recorded == expected
    for table, digest in GOLDENS[(golden_key, scale)][fmt].items():
        path = directory / f"{table}.{EXTENSIONS[fmt][benchmark]}"
        with path.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == digest, table
        if fmt == "parquet":
            assert pq.read_metadata(path).num_rows == expected[table], table
        else:
            with path.open("rb") as stream:
                lines = sum(1 for _ in stream)
            assert lines == expected[table] + (1 if benchmark == "vector_search" else 0), table
    return manifest


@pytest.mark.parametrize("scale", H2ODB_ROWS)
def test_released_h2odb_counts(scale: float) -> None:
    assert dict(benchbox_datagen.row_counts("h2odb", scale)) == _expected_rows("h2odb", scale)


@pytest.mark.parametrize("scale", VECTOR_SCALES)
@pytest.mark.parametrize("dimensions", [16, 128, 1536, 131_072])
def test_released_vector_counts_agree_between_row_counts_and_sizing_function(scale: float, dimensions: int) -> None:
    counts = benchbox_datagen.row_counts("vector_search", scale, options={"dimensions": dimensions})
    assert dict(counts) == _expected_rows("vector_search", scale, dimensions)


@pytest.mark.parametrize("scale", [0.01, 0.1])
def test_h2odb_default_matches_release_goldens(scale: float, tmp_path: Path) -> None:
    benchmark = H2ODB(scale_factor=scale, output_dir=tmp_path)
    paths = benchmark.generate_data()
    assert {Path(path).name for path in paths.values()} == {"trips.tbl"}
    _assert_output(tmp_path, "h2odb", "h2odb", scale, "tbl")
    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", benchmark.get_schema()
    )
    _assert_output(tmp_path, "h2odb", "h2odb", scale, "parquet")


@pytest.mark.parametrize("scale", [0.01, 0.1])
@pytest.mark.parametrize("dimensions", [16, 128])
def test_vector_search_default_matches_release_goldens(scale: float, dimensions: int, tmp_path: Path) -> None:
    benchmark = VectorSearch(scale_factor=scale, output_dir=tmp_path, dimensions=dimensions)
    paths = benchmark.generate_data()
    assert {Path(path).name for path in paths.values()} == {"vectors.csv", "vector_queries.csv"}
    key = f"vector_search_{dimensions}"
    manifest = _assert_output(tmp_path, "vector_search", key, scale, "tbl", dimensions)
    assert manifest["native_options"] == {"dimensions": dimensions}
    assert manifest["tables"]["vectors"]["formats"]["tbl"][0]["metadata"]["csv_has_header"] is True
    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", benchmark.get_schema()
    )
    _assert_output(tmp_path, "vector_search", key, scale, "parquet", dimensions)
    embedding = pq.read_schema(tmp_path / "vectors.parquet").field("embedding").type
    assert embedding.list_size == dimensions


@pytest.mark.parametrize("benchmark_name", ["h2odb", "vector_search"])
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
    skipped = [row for row in result.query_results if row["status"] == "SKIPPED"]
    assert result.successful_queries == result.total_queries - len(skipped)
    if benchmark_name == "vector_search":
        if skipped:
            assert {row["query_id"] for row in skipped} == {"Q5"}
            assert all("VSS" in row["error_message"] or "HNSW" in row["error_message"] for row in skipped)
            assert result.vector_search is None
        else:
            assert result.vector_search["measurements"] == 1
            assert result.vector_search["operator"] == "HNSW_INDEX_SCAN"
    else:
        assert not skipped
    assert result.data_generation_hash == compute_datagen_identity_hash(
        benchmark_name,
        {"options": {"dimensions": 128}} if benchmark_name == "vector_search" else None,
        backend=NATIVE_BACKEND_NAME,
        scale_factor=0.01,
        output_stamp=registry_output_stamp(benchmark_name, 0.01, None),
    )
    if benchmark_name == "vector_search":
        from benchbox.core.results.schema import build_result_payload

        assert build_result_payload(result)["benchmark"]["dimensions"] == 128


@pytest.mark.parametrize("scale, capped", [(0.001, False), (0.27, True)])
def test_native_vector_parquet_identity_tracks_physical_groups(tmp_path: Path, scale: float, capped: bool) -> None:
    from benchbox.core.runner.runner import _manifest_matches_effective_configuration

    benchmark = VectorSearch(scale_factor=scale, dimensions=1536, output_dir=tmp_path)
    benchmark.generate_data()
    path = tmp_path / MANIFEST_FILENAME
    FormatConversionOrchestrator().convert_benchmark_tables(path, tmp_path, "parquet", benchmark.get_schema())
    manifest = json.loads(path.read_text(encoding="utf-8"))
    config = BenchmarkConfig(name="vector_search", display_name="Vector Search", scale_factor=scale)
    assert _manifest_matches_effective_configuration(benchmark, config, manifest)
    nominal = compute_datagen_identity_hash(
        "vector_search",
        {"options": {"dimensions": 1536}},
        backend=NATIVE_BACKEND_NAME,
        backend_version=manifest["generator_backend_version"],
        scale_factor=scale,
        parquet_writer=manifest["parquet_writer"],
        parquet_row_group_size=122_880,
        output_stamp=recorded_output_stamp(manifest),
    )
    metadata = pq.read_metadata(tmp_path / "vectors.parquet")
    if not capped:
        assert metadata.num_row_groups == 1
        assert "parquet_table_layouts" not in manifest
        assert manifest["parquet_data_generation_identity_hash"] == nominal
        return

    assert metadata.num_row_groups > 1
    groups = [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)]
    assert sum(groups) < 122_880
    assert manifest["parquet_row_group_size"] == 122_880
    assert manifest["parquet_table_layouts"] == {
        "vectors": {"row_group_size": 122_880, "row_group_bytes": 128 * 1024**2, "row_group_rows": groups}
    }
    assert manifest["parquet_data_generation_identity_hash"] != nominal
    manifest["parquet_table_layouts"]["vectors"]["row_group_rows"] = [sum(groups)]
    assert not _manifest_matches_effective_configuration(benchmark, config, manifest)


def test_vector_width_controls_reuse_and_exported_identity(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _manifest_matches_effective_configuration
    from benchbox.utils.datagen_version import resolve_manifest_datagen_hash

    config = BenchmarkConfig(name="vector_search", display_name="Vector Search", scale_factor=0.0001)
    narrow, wide = (
        VectorSearch(scale_factor=config.scale_factor, output_dir=tmp_path, dimensions=width) for width in (128, 768)
    )
    narrow.generate_data()
    original = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert _manifest_matches_effective_configuration(narrow, config, original)
    assert not _manifest_matches_effective_configuration(wide, config, original)
    assert not _manifest_matches_effective_configuration(
        narrow, config, {**original, "data_generation_configuration": None}
    )

    wide.generate_data()
    regenerated = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert _manifest_matches_effective_configuration(wide, config, regenerated)
    assert not _manifest_matches_effective_configuration(narrow, config, regenerated)
    assert resolve_manifest_datagen_hash(original) != resolve_manifest_datagen_hash(regenerated)


def test_api_does_not_reuse_incompatible_backend_data(tmp_path: Path) -> None:
    legacy = H2ODB(scale_factor=0.001, output_dir=tmp_path, datagen_backend="legacy")
    native = H2ODB(scale_factor=0.001, output_dir=tmp_path)
    legacy.generate_data()
    legacy_manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert legacy_manifest.get("generator_backend", "legacy") == "legacy"
    native.generate_data()
    native_manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert native_manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert native_manifest["row_counts_source"] == "measured"


def test_vector_search_dimensions_beyond_the_native_limit_fail_by_name(tmp_path: Path) -> None:
    refusal = "BenchBox supports at most 65536 vector dimensions.*65537"
    default = VectorSearch(scale_factor=0.00001, output_dir=tmp_path / "default", dimensions=65_537)
    with pytest.raises(DatagenBackendError, match=refusal):
        default.generate_data()
    with pytest.raises(DatagenBackendError, match=refusal):
        VectorSearch(scale_factor=0.00001, output_dir=tmp_path / "native", dimensions=65_537, datagen_backend="native")
    with pytest.raises(DatagenBackendError, match="generated by benchbox-datagen only"):
        VectorSearch(scale_factor=0.00001, output_dir=tmp_path / "legacy", dimensions=65_537, datagen_backend="legacy")
    for name in ("default", "native", "legacy"):
        assert not (tmp_path / name / MANIFEST_FILENAME).exists()


@pytest.mark.parametrize("backend", [None, "native"])
def test_api_compresses_h2odb_natively(backend: str | None, tmp_path: Path) -> None:
    options = {"datagen_backend": backend} if backend else {}
    H2ODB(scale_factor=0.001, output_dir=tmp_path / "plain").generate_data()
    H2ODB(
        scale_factor=0.001,
        output_dir=tmp_path / "compressed",
        compress_data=True,
        compression_type="gzip",
        **options,
    ).generate_data()
    manifest = json.loads((tmp_path / "compressed" / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["compression"]["type"] == "gzip"
    with gzip.open(tmp_path / "compressed" / "trips.tbl.gz", "rb") as stream:
        assert stream.read() == (tmp_path / "plain" / "trips.tbl").read_bytes()


@pytest.mark.parametrize("backend", [None, "native"])
def test_api_compresses_vector_search_natively(backend: str | None, tmp_path: Path) -> None:
    options = {"datagen_backend": backend} if backend else {}
    VectorSearch(scale_factor=0.001, output_dir=tmp_path / "plain", dimensions=8).generate_data()
    VectorSearch(
        scale_factor=0.001,
        output_dir=tmp_path / "compressed",
        dimensions=8,
        compress_data=True,
        compression_type="zstd",
        **options,
    ).generate_data()
    manifest = json.loads((tmp_path / "compressed" / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["compression"]["type"] == "zstd"
    with (
        CompressionManager()
        .get_compressor("zstd")
        .open_for_read(tmp_path / "compressed" / "vectors.csv.zst", "rb") as stream
    ):
        assert stream.read() == (tmp_path / "plain" / "vectors.csv").read_bytes()


def test_cli_default_and_legacy_use_separate_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    runner = CliRunner()
    args = ["--benchmark", "h2odb", "--scale", "0.01"]
    default = runner.invoke(cli, ["datagen", *args], catch_exceptions=False)
    assert default.exit_code == 0, default.output
    legacy = runner.invoke(cli, ["datagen", *args, "--datagen-backend", "legacy"], catch_exceptions=False)
    assert legacy.exit_code == 0, legacy.output
    manifests = list((tmp_path / "datagen").glob(f"h2odb*/{MANIFEST_FILENAME}"))
    backends = {json.loads(path.read_text(encoding="utf-8")).get("generator_backend", "legacy") for path in manifests}
    assert backends == {NATIVE_BACKEND_NAME, "legacy"}


def test_cli_refuses_legacy_vector_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    args = ["datagen", "--benchmark", "vector_search", "--scale", "0.01"]
    legacy = CliRunner().invoke(cli, [*args, "--datagen-backend", "legacy"], catch_exceptions=False)
    assert legacy.exit_code != 0
    assert "generated by benchbox-datagen only" in legacy.output
    assert not list((tmp_path / "datagen").glob(f"vector_search*/{MANIFEST_FILENAME}"))


def test_cli_default_refuses_vector_search_beyond_the_native_dimension_limit_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    widest = resolve_datagen_backend("vector_search", scale_factor=0.01, benchmark_options={"dimensions": 65_536})
    assert widest.backend == "native"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    runner = CliRunner()
    args = ["run", "--benchmark", "vector_search", "--scale", "0.01", "--phases", "generate", "--non-interactive"]
    args += ["--benchmark-option", "dimensions=65537", "--dry-run", str(tmp_path / "plan")]
    import benchbox.cli.commands.run as run_module

    resolved: list[str] = []
    real_resolve = run_module.resolve_datagen_backend

    def recording_resolve(*call_args, **call_kwargs):
        selection = real_resolve(*call_args, **call_kwargs)
        resolved.append(selection.backend)
        return selection

    monkeypatch.setattr(run_module, "resolve_datagen_backend", recording_resolve)
    default = runner.invoke(cli, args, catch_exceptions=False)
    assert default.exit_code == ExitCode.USAGE, default.output
    assert "BenchBox supports at most 65536 vector dimensions" in default.output
    assert "65537" in default.output
    assert not (tmp_path / "plan").exists()
    assert resolved == []
    legacy = runner.invoke(cli, [*args, "--datagen-backend", "legacy"], catch_exceptions=False)
    assert legacy.exit_code == ExitCode.USAGE, legacy.output
    assert "generated by benchbox-datagen only" in legacy.output
    assert resolved == []
