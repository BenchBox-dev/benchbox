from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow.parquet as pq
import pytest

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

duckdb = pytest.importorskip("duckdb", reason="DuckDB not installed")

from benchbox import TPCDS, TPCH
from benchbox.core.results.result_digest import compute_result_digest
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _validate_manifest_if_present, get_table_schemas_from_benchmark
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpcds.refresh_data import SOURCE_TABLES, generate_refresh_sets
from benchbox.core.tpch.refresh import generate_refresh_update_sets
from benchbox.core.validation.engines import DataValidationEngine
from benchbox.utils.compression import CompressionManager
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, BoundDatagenBackend
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import NativeLibraryRequest, bind_datagen_backend, write_native_tables
from tests.native_contract_stub import assert_manifest_records_registry_contract
from tests.native_parity_scales import TPCDS_PARITY_SCALES, TPCH_PARITY_SCALES

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.data_generation,
    pytest.mark.timeout(1800),
]

LARGEST_LOCAL_SCALE = 1.0
REFRESH_PARITY_SCALES = (0.01, 1.0)
CHUNK = 1 << 22
COMPARE_BUCKET_ROWS = 16_000_000


def _parity_scales(default: tuple[float, ...]) -> tuple[float, ...]:
    override = os.environ.get("BENCHBOX_NATIVE_PARITY_SCALES", "").strip()
    if not override:
        return default
    return tuple(float(value) for value in override.split(",") if value.strip())


TPCH_SCALES = tuple(scale for scale in _parity_scales(TPCH_PARITY_SCALES) if scale >= 0.01)
TPCDS_SCALES = _parity_scales(TPCDS_PARITY_SCALES)


def _require_runner_for_large_scale(scale: float) -> None:
    if scale > LARGEST_LOCAL_SCALE and os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip(f"SF {scale:g} parity runs only on CI runners")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest(directory: Path) -> dict:
    return json.loads((directory / "_datagen_manifest.json").read_text(encoding="utf-8"))


def _manifest_files(manifest: dict) -> dict[str, list[dict]]:
    files: dict[str, list[dict]] = {}
    for table, entry in manifest["tables"].items():
        files[table] = entry["formats"]["tbl"] if isinstance(entry, dict) else entry
    return files


def _generate(cls, scale: float, directory: Path, *, native: bool):
    benchmark = cls(scale_factor=scale, output_dir=directory)
    bind_datagen_backend(benchmark, "native" if native else "legacy", None)
    benchmark.generate_data()
    return benchmark


def _table_hashes(directory: Path, manifest: dict) -> dict[str, list[tuple[str, str]]]:
    return {
        table: [(Path(entry["path"]).name, _sha256(directory / entry["path"])) for entry in entries]
        for table, entries in _manifest_files(manifest).items()
    }


@pytest.mark.parametrize(("cls", "name", "suffix"), [(TPCH, "tpch", ".tbl"), (TPCDS, "tpcds", ".dat")])
def test_compression_transitions_preserve_delimited_data(cls, name, suffix, tmp_path):
    config = BenchmarkConfig(name=name, display_name=name, scale_factor=0.01)
    codecs = CompressionManager()
    reference = _generate(cls, config.scale_factor, tmp_path, native=True)
    reference_files = _manifest_files(_manifest(tmp_path))
    reference_hashes = _table_hashes(tmp_path, _manifest(tmp_path))
    assert _validate_manifest_if_present(reference, config, quiet=True)[0]

    for codec, level, extension, magic, reuse in (
        ("gzip", 1, ".gz", b"\x1f\x8b", False),
        ("gzip", 5, ".gz", b"\x1f\x8b", False),
        ("gzip", 5, ".gz", b"\x1f\x8b", True),
        ("zstd", 3, ".zst", b"\x28\xb5\x2f\xfd", False),
        ("none", None, "", b"", False),
    ):
        benchmark = cls(
            scale_factor=config.scale_factor,
            output_dir=tmp_path,
            compress_data=codec != "none",
            compression_type=codec,
            compression_level=level,
        )
        assert _validate_manifest_if_present(benchmark, config, quiet=True)[0] is reuse
        before = {path: path.stat().st_mtime_ns for path in tmp_path.glob(f"*{suffix}*")}
        benchmark.generate_data()
        manifest = _manifest(tmp_path)
        assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
        assert_manifest_records_registry_contract(manifest, manifest["benchmark"])
        assert manifest["compression"] == {
            "enabled": codec != "none",
            "type": codec if codec != "none" else None,
            "level": level,
        }
        files = _manifest_files(manifest)
        assert files.keys() - {"dbgen_version"} == reference_files.keys()
        expected_paths = set()
        for table, entries in files.items():
            (entry,) = entries
            path = tmp_path / entry["path"]
            expected_paths.add(path)
            assert path.name.endswith(suffix + extension)
            assert entry["size_bytes"] == path.stat().st_size
            if table in reference_files:
                assert entry["row_count"] == reference_files[table][0]["row_count"]
            with path.open("rb") as stream:
                assert stream.read(len(magic)) == magic
            if table in reference_hashes:
                with codecs.get_compressor(codec).open_for_read(path, "rb") as stream:
                    assert hashlib.file_digest(stream, "sha256").hexdigest() == reference_hashes[table][0][1]
        assert set(tmp_path.glob(f"*{suffix}*")) == expected_paths
        fact = "lineitem" if name == "tpch" else "store_sales"
        (fact_entry,) = files[fact]
        with duckdb.connect() as con:
            count = con.execute(
                "SELECT count(*) FROM read_csv(?, delim='|', header=false, all_varchar=true)",
                [str(tmp_path / fact_entry["path"])],
            ).fetchone()
        assert count == (fact_entry["row_count"],)
        assert _validate_manifest_if_present(benchmark, config, quiet=True)[0]

        if reuse:
            assert {path: path.stat().st_mtime_ns for path in expected_paths} == before


@pytest.mark.parametrize(("cls", "suffix", "table"), [(TPCH, ".tbl", "nation"), (TPCDS, ".dat", "call_center")])
def test_failed_native_compressed_generation_cleans_partial_output_and_retries(
    cls, suffix, table, tmp_path, monkeypatch
):
    benchmark = cls(scale_factor=0.01, output_dir=tmp_path, compress_data=True, compression_type="gzip")
    unrelated = tmp_path / "keep.txt"
    unrelated.touch()
    real = benchbox_datagen.write_tables

    def fail_after_partial_write(benchmark_name, scale_factor, output_dir, **options):
        (Path(output_dir) / f"{table}{suffix}.gz").write_bytes(b"partial")
        raise OSError("stream write failed")

    monkeypatch.setattr(benchbox_datagen, "write_tables", fail_after_partial_write)
    with pytest.raises(OSError, match="stream write failed"):
        benchmark.generate_data()
    assert not list(tmp_path.glob(f"*{suffix}*"))
    assert not (tmp_path / "_datagen_manifest.json").exists()
    assert unrelated.exists()

    monkeypatch.setattr(benchbox_datagen, "write_tables", real)
    benchmark.generate_data()
    (entry,) = _manifest_files(_manifest(tmp_path))[table]
    with CompressionManager().get_compressor("gzip").open_for_read(tmp_path / entry["path"], "rb") as stream:
        assert sum(1 for _ in stream) == entry["row_count"] > 0


BOUNDED_WRITE_SCRIPT = """
import resource, signal, sys
from pathlib import Path
from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_tables
limit = int(sys.argv[3])
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
compression = None if sys.argv[4] == "none" else {"codec": sys.argv[4], "level": 1}
generation = write_native_tables(NativeLibraryRequest(sys.argv[1], 0.05, compression=compression), Path(sys.argv[2]))
print(sum(file.rows for file in generation.files.values()))
"""


@pytest.mark.parametrize("codec", ["gzip", "zstd"])
def test_native_compression_never_stages_a_raw_table_file(codec, tmp_path):
    plain = tmp_path / "plain"
    write_native_tables(NativeLibraryRequest("tpch", 0.05), plain)
    largest_raw = max(path.stat().st_size for path in plain.iterdir())
    limit = largest_raw * 2 // 3
    runs = {}
    for compressed in (False, True):
        out = tmp_path / ("compressed" if compressed else "unbounded_plain")
        runs[compressed] = subprocess.run(
            [sys.executable, "-c", BOUNDED_WRITE_SCRIPT, "tpch", str(out), str(limit), codec if compressed else "none"],
            capture_output=True,
            text=True,
            check=False,
        )
    assert runs[False].returncode != 0
    assert runs[True].returncode == 0, runs[True].stderr
    sizes = [path.stat().st_size for path in (tmp_path / "compressed").iterdir()]
    assert max(sizes) <= limit < largest_raw
    codecs = CompressionManager()
    for path in (tmp_path / "compressed").iterdir():
        with codecs.get_compressor(codec).open_for_read(path, "rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == _sha256(
                plain / path.name.removesuffix(".gz" if codec == "gzip" else ".zst")
            )


def _row_counts(manifest: dict) -> dict[str, int]:
    return {table: sum(entry["row_count"] for entry in entries) for table, entries in _manifest_files(manifest).items()}


@dataclass
class ParityPair:
    legacy: object
    native: object
    legacy_dir: Path
    native_dir: Path
    scale: float
    _parquet: dict = field(default_factory=dict)

    def parquet(self) -> tuple[dict, dict]:
        if not self._parquet:
            schemas = get_table_schemas_from_benchmark(self.legacy)
            orchestrator = FormatConversionOrchestrator()
            options = ConversionOptions(compression="zstd")
            for label, directory in (("legacy", self.legacy_dir), ("native", self.native_dir)):
                self._parquet[label] = orchestrator.convert_benchmark_tables(
                    directory / "_datagen_manifest.json", directory, "parquet", schemas, options
                )
        return self._parquet["legacy"], self._parquet["native"]


def _build_pair(cls, scale: float, tmp_path_factory: pytest.TempPathFactory) -> tuple[ParityPair, Path]:
    _require_runner_for_large_scale(scale)
    root = tmp_path_factory.mktemp(f"{cls.__name__.lower()}-{scale:g}")
    legacy_dir = root / "legacy"
    native_dir = root / "native"
    legacy = _generate(cls, scale, legacy_dir, native=False)
    native = _generate(cls, scale, native_dir, native=True)
    return ParityPair(legacy, native, legacy_dir, native_dir, scale), root


@pytest.fixture(scope="module", params=TPCH_SCALES, ids=lambda scale: f"sf{scale:g}")
def tpch_pair(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    pair, root = _build_pair(TPCH, request.param, tmp_path_factory)
    yield pair
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="module", params=TPCDS_SCALES, ids=lambda scale: f"sf{scale:g}")
def tpcds_pair(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    pair, root = _build_pair(TPCDS, request.param, tmp_path_factory)
    yield pair
    shutil.rmtree(root, ignore_errors=True)


def _assert_parquet_values_match(
    legacy_results: dict, native_results: dict, tables: list[str], temp_directory: Path
) -> None:
    connection = duckdb.connect(config={"memory_limit": "4GB", "threads": 4, "temp_directory": str(temp_directory)})
    try:
        for table in tables:
            legacy_file = str(legacy_results[table].output_files[0])
            native_file = str(native_results[table].output_files[0])
            assert native_results[table].row_count == legacy_results[table].row_count, table
            legacy_schema = [(field.name, str(field.type)) for field in pq.read_schema(legacy_file)]
            native_schema = [(field.name, str(field.type)) for field in pq.read_schema(native_file)]
            assert native_schema == legacy_schema, table
            columns = ", ".join(f'"{name}"' for name, _ in legacy_schema)
            buckets = max(1, -(-legacy_results[table].row_count // COMPARE_BUCKET_ROWS))
            for bucket in range(buckets):
                predicate = f"hash({columns}) % {buckets} = {bucket}" if buckets > 1 else "true"
                for left, right in ((legacy_file, native_file), (native_file, legacy_file)):
                    missing = connection.execute(
                        f"SELECT count(*) FROM (SELECT {columns} FROM read_parquet('{left}') WHERE {predicate} "
                        f"EXCEPT ALL SELECT {columns} FROM read_parquet('{right}') WHERE {predicate})"
                    ).fetchone()[0]
                    assert missing == 0, f"{table}: {missing} rows differ in bucket {bucket}/{buckets}"
    finally:
        connection.close()


@pytest.mark.tpch
def test_tpch_native_backend_matches_legacy_dbgen_through_benchbox(tpch_pair: ParityPair) -> None:
    legacy_manifest = _manifest(tpch_pair.legacy_dir)
    native_manifest = _manifest(tpch_pair.native_dir)
    assert "generator_backend" not in legacy_manifest
    assert native_manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert_manifest_records_registry_contract(native_manifest, native_manifest["benchmark"])
    assert _row_counts(native_manifest) == _row_counts(legacy_manifest)
    assert _table_hashes(tpch_pair.native_dir, native_manifest) == _table_hashes(tpch_pair.legacy_dir, legacy_manifest)


@pytest.mark.tpch
def test_tpch_native_delimited_output_is_thread_invariant_and_matches_dbgen(
    tpch_pair: ParityPair, tmp_path: Path
) -> None:
    expected = {
        table: _sha256(tpch_pair.legacy_dir / entries[0]["path"])
        for table, entries in _manifest_files(_manifest(tpch_pair.legacy_dir)).items()
    }
    for threads in (1, None):
        generation = write_native_tables(
            NativeLibraryRequest("tpch", tpch_pair.scale), tmp_path / f"threads-{threads}", threads=threads
        )
        assert {table: _sha256(file.path) for table, file in generation.files.items()} == expected
        shutil.rmtree(tmp_path / f"threads-{threads}")


@pytest.mark.tpch
@pytest.mark.parametrize("parts", [2, 3])
def test_tpch_native_parts_concatenate_to_the_legacy_files(tpch_pair: ParityPair, tmp_path: Path, parts: int) -> None:
    expected = {
        table: _sha256(tpch_pair.legacy_dir / entries[0]["path"])
        for table, entries in _manifest_files(_manifest(tpch_pair.legacy_dir)).items()
    }
    generation = write_native_tables(NativeLibraryRequest("tpch", tpch_pair.scale), tmp_path, parts=parts)
    actual = {}
    for table, file in generation.files.items():
        digest = hashlib.sha256()
        for part in file.parts:
            digest.update(part.path.read_bytes())
        actual[table] = digest.hexdigest()
    assert actual == expected
    assert {table: file.rows for table, file in generation.files.items()} == _row_counts(
        _manifest(tpch_pair.legacy_dir)
    )


@pytest.mark.tpch
def test_tpch_native_parquet_values_match_legacy_converter_both_directions(
    tpch_pair: ParityPair, tmp_path: Path
) -> None:
    legacy_results, native_results = tpch_pair.parquet()
    native_manifest = _manifest(tpch_pair.native_dir)
    assert native_manifest["parquet_writer"] == "benchbox-datagen-0"
    assert native_manifest["parquet_row_group_size"] == 122_880
    assert native_manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert sorted(native_results) == sorted(legacy_results)
    _assert_parquet_values_match(legacy_results, native_results, sorted(legacy_results), tmp_path)


@pytest.mark.tpch
def test_tpch_native_query_result_digests_match_legacy(tpch_pair: ParityPair, tmp_path: Path) -> None:
    legacy_results, native_results = tpch_pair.parquet()
    digests = []
    for results in (legacy_results, native_results):
        connection = duckdb.connect(config={"memory_limit": "3GB", "threads": 4, "temp_directory": str(tmp_path)})
        try:
            for table, result in results.items():
                connection.execute(f"CREATE VIEW \"{table}\" AS SELECT * FROM read_parquet('{result.output_files[0]}')")
            per_query = {}
            for query_id in range(1, 23):
                sql = tpch_pair.legacy.get_query(query_id, seed=1, scale_factor=tpch_pair.scale, dialect="duckdb")
                rows = None
                for statement in (part.strip() for part in sql.split(";")):
                    if statement:
                        cursor = connection.execute(statement)
                        if cursor.description is not None:
                            rows = cursor.fetchall()
                per_query[query_id] = compute_result_digest(rows or [])
            digests.append(per_query)
        finally:
            connection.close()
    assert digests[1] == digests[0]


@pytest.mark.tpcds
def test_tpcds_native_backend_matches_legacy_dsdgen_through_benchbox(tpcds_pair: ParityPair) -> None:
    legacy_manifest = _manifest(tpcds_pair.legacy_dir)
    native_manifest = _manifest(tpcds_pair.native_dir)
    assert "generator_backend" not in legacy_manifest
    assert native_manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert_manifest_records_registry_contract(native_manifest, native_manifest["benchmark"])

    native_tables = set(native_manifest["tables"])
    assert len(native_tables) == 24
    assert set(legacy_manifest["tables"]) - native_tables == {"dbgen_version"}
    assert native_tables < set(legacy_manifest["tables"])
    assert native_manifest["excluded_tables"] == ["dbgen_version"]
    assert native_manifest["table_count"] == 24
    assert native_manifest["row_counts_source"] == "measured"
    validation = DataValidationEngine().validate_generated_data(tpcds_pair.native_dir / "_datagen_manifest.json")
    assert validation.errors == []

    legacy_files = _manifest_files(legacy_manifest)
    native_files = _manifest_files(native_manifest)
    for table in sorted(native_tables):
        legacy_rows = sum(entry["row_count"] for entry in legacy_files[table])
        native_rows = sum(entry["row_count"] for entry in native_files[table])
        assert native_rows == legacy_rows, table
        legacy_hash = _sha256(tpcds_pair.legacy_dir / legacy_files[table][0]["path"])
        native_hash = _sha256(tpcds_pair.native_dir / native_files[table][0]["path"])
        assert native_hash == legacy_hash, table


@pytest.mark.tpcds
def test_tpcds_native_parquet_values_match_legacy_converter_both_directions(
    tpcds_pair: ParityPair, tmp_path: Path
) -> None:
    legacy_results, native_results = tpcds_pair.parquet()
    native_manifest = _manifest(tpcds_pair.native_dir)
    assert native_manifest["parquet_writer"] == "benchbox-datagen-0"
    native_tables = sorted(native_manifest["tables"])
    assert len(native_tables) == 24
    assert set(native_tables) <= set(native_results)
    _assert_parquet_values_match(legacy_results, native_results, native_tables, tmp_path)
    assert {table: native_results[table].row_count for table in native_tables} == _row_counts(native_manifest)


@pytest.mark.tpch
@pytest.mark.parametrize("scale", REFRESH_PARITY_SCALES, ids=lambda scale: f"sf{scale:g}")
def test_tpch_native_refresh_matches_dbgen_update_files(tmp_path: Path, scale: float) -> None:
    sets = 2
    legacy = generate_refresh_update_sets(scale, 1, sets, tmp_path / "legacy")
    native = generate_refresh_update_sets(
        scale, 1, sets, tmp_path / "native", backend=BoundDatagenBackend("native", benchbox_datagen.__version__)
    )
    assert sorted(native) == sorted(legacy) == [1, 2]
    for set_id in legacy:
        for attribute in ("orders_path", "lineitem_path", "delete_path"):
            legacy_path = getattr(legacy[set_id], attribute)
            native_path = getattr(native[set_id], attribute)
            assert native_path.name == legacy_path.name
            assert _sha256(native_path) == _sha256(legacy_path), native_path.name


@pytest.mark.tpcds
@pytest.mark.parametrize("seed", [None, 7], ids=["default-seed", "seed7"])
@pytest.mark.parametrize("scale", REFRESH_PARITY_SCALES, ids=lambda scale: f"sf{scale:g}")
def test_tpcds_native_refresh_matches_dsdgen_update_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scale: float, seed: int | None
) -> None:
    legacy = generate_refresh_sets(scale, 1, 2, tmp_path / "legacy", seed)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("dsdgen must not run for a native refresh set")

    monkeypatch.setattr("benchbox.core.tpcds.generator.TPCDSDataGenerator", forbidden)
    native = generate_refresh_sets(
        scale, 1, 2, tmp_path / "native", seed, backend=BoundDatagenBackend("native", benchbox_datagen.__version__)
    )

    assert sorted(native) == sorted(legacy) == [1, 2]
    legacy_files = sorted(path.name for path in (tmp_path / "legacy").iterdir())
    assert sorted(path.name for path in (tmp_path / "native").iterdir()) == legacy_files
    assert len(legacy_files) >= 2 * len(SOURCE_TABLES)
    for name in legacy_files:
        assert _sha256(tmp_path / "native" / name) == _sha256(tmp_path / "legacy" / name), name
    for set_id in legacy:
        assert dict(native[set_id].row_counts) == dict(legacy[set_id].row_counts)
