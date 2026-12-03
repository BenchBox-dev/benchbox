from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

duckdb = pytest.importorskip("duckdb", reason="DuckDB not installed")

from benchbox.core.expected_results.row_count_references import QUERY_IDS
from benchbox.core.expected_results.ssb_results import ssb_expected_row_counts
from benchbox.core.ssb.benchmark import SSBBenchmark
from benchbox.core.ssb.generator import SSB_TABLES, SSBDataGenerator
from benchbox.core.ssb.row_counts import ssb_specification_row_counts
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_version import manifest_datagen_is_current

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.data_generation,
]

NATIVE_TABLE_SHA256 = {
    0.01: {
        "customer": "0536755eb97daae0745a94e8fc5a56efd30b3bdecbb066c2fc7c578660021a2a",
        "date": "1c61cb7e2ca8405acf18bbc6adba75ad89dee592f1614ad741d9e17246289d37",
        "lineorder": "a913882b75645780ba3aea1f12b41a8c2ecc08bb7fe7257630bb78935e29c2b8",
        "part": "039990d2bc54034c23db10e6b946c6b3c1f0ee035828f7c08a65125a711aad42",
        "supplier": "64ec3188297a2b48d2eea1fd263ce12d1fb8ade397027ac2c3d121e5950cbe17",
    },
    0.1: {
        "customer": "661ae2b22d9349e2f912de23d72864f9415b2a2f0fd6ff4aa7a9fb2cf95d5a9f",
        "date": "1c61cb7e2ca8405acf18bbc6adba75ad89dee592f1614ad741d9e17246289d37",
        "lineorder": "244b5d6a549521d2436bc74ecd49593af9b17910e6c330f5c8ad49ca26037c7a",
        "part": "5aac5dfa6357ba574bb456ce464972a0434fac8990e377a8726301f9e5985e54",
        "supplier": "685cd5fbcc025c7fe2c69b07e11d5a0c13a87c332be051ea7e8317aa5cde4b84",
    },
}
SCALES = tuple(NATIVE_TABLE_SHA256)
ROW_COUNT_SCALES = (0.01, 0.1, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 7.0, 8.0, 10.0, 100.0)


def _native_generator(scale_factor: float, output_dir: Path) -> SSBDataGenerator:
    generator = SSBDataGenerator(scale_factor=scale_factor, output_dir=output_dir, quiet=True)
    generator.datagen_binding = BoundDatagenBackend("native", str(benchbox_datagen.__version__))
    return generator


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module", params=SCALES, ids=lambda scale: f"sf{scale:g}")
def native_ssb(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    scale = request.param
    output_dir = tmp_path_factory.mktemp(f"native_ssb_{scale:g}")
    paths = _native_generator(scale, output_dir).generate_data()
    return scale, output_dir, paths


@pytest.mark.parametrize("scale", ROW_COUNT_SCALES)
def test_library_row_counts_follow_the_ssb_specification(scale: float) -> None:
    assert dict(benchbox_datagen.row_counts("ssb", scale)) == ssb_specification_row_counts(scale)


def test_part_and_date_rows_follow_the_specification_formula() -> None:
    expected_part = {1.0: 200_000, 2.0: 400_000, 3.0: 400_000, 4.0: 600_000, 10.0: 800_000}
    for scale, part_rows in expected_part.items():
        counts = dict(benchbox_datagen.row_counts("ssb", scale))
        assert counts["part"] == part_rows
        assert counts["date"] == 2_556


def test_golden_per_table_sha256(native_ssb) -> None:
    scale, _, paths = native_ssb
    assert set(paths) == set(SSB_TABLES)
    assert {table: _sha256(Path(path)) for table, path in paths.items()} == NATIVE_TABLE_SHA256[scale]


def test_generated_row_counts_match_the_specification(native_ssb) -> None:
    scale, _, paths = native_ssb
    expected = ssb_specification_row_counts(scale)
    for table, path in paths.items():
        with Path(path).open("rb") as handle:
            assert sum(1 for _ in handle) == expected[table], table


def test_manifest_records_backend_and_generator_version(native_ssb) -> None:
    scale, output_dir, _ = native_ssb
    manifest = json.loads((output_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["benchmark"] == "ssb"
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["generator_backend_version"] == str(benchbox_datagen.__version__)
    assert manifest["benchmark_datagen_version"] == 2
    assert manifest["data_generation_version"] == 1
    expected = ssb_specification_row_counts(scale)
    recorded = {table: entry["formats"]["tbl"][0]["row_count"] for table, entry in manifest["tables"].items()}
    assert recorded == expected
    assert manifest_datagen_is_current(
        manifest, "ssb", expected_backend="native", expected_backend_version=str(benchbox_datagen.__version__)
    )
    assert not manifest_datagen_is_current(manifest, "ssb", expected_backend="legacy")


def test_native_generation_is_repeatable(tmp_path: Path) -> None:
    first = _native_generator(0.01, tmp_path / "a").generate_data()
    second = _native_generator(0.01, tmp_path / "b").generate_data()
    assert {table: _sha256(Path(path)) for table, path in first.items()} == {
        table: _sha256(Path(path)) for table, path in second.items()
    }


def test_native_rejects_compression_and_table_subsets(tmp_path: Path) -> None:
    compressed = SSBDataGenerator(
        scale_factor=0.01, output_dir=tmp_path / "c", quiet=True, compress_data=True, compression_type="zstd"
    )
    compressed.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    with pytest.raises(DatagenBackendError, match="uncompressed"):
        compressed.generate_data()
    with pytest.raises(DatagenBackendError, match="all SSB tables"):
        _native_generator(0.01, tmp_path / "s").generate_data(["date"])


def test_queries_return_the_recorded_native_row_counts(native_ssb, tmp_path: Path) -> None:
    scale, _, paths = native_ssb
    benchmark = SSBBenchmark(scale_factor=scale, output_dir=tmp_path / "bench")
    connection = duckdb.connect()
    try:
        connection.execute(benchmark.get_create_tables_sql("duckdb"))
        for table in SSB_TABLES:
            connection.execute(f"COPY {table} FROM '{paths[table]}' (DELIMITER '|', HEADER false)")
        queries = benchmark.get_queries("duckdb")
        actual = {
            query_id: len(connection.execute(queries[f"Q{query_id}"]).fetchall()) for query_id in QUERY_IDS["ssb"]
        }
    finally:
        connection.close()
    assert actual == ssb_expected_row_counts(scale, native=True)
