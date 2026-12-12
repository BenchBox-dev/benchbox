from __future__ import annotations

import pytest
import zstandard

from benchbox.core.flightdata.benchmark import FlightDataBenchmark
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
]


def test_flightdata_benchmark_supports_compressed_generation(tmp_path):
    benchmark = FlightDataBenchmark(
        scale_factor=0.01, output_dir=tmp_path, seed=42, compress_data=True, compression_type="zstd"
    )

    paths = benchmark.generate_data()
    assert {path.name for path in paths} == {"airlines.csv.zst", "airports.csv.zst", "flights.csv.zst"}
    for path in paths:
        with zstandard.open(path, "rt", encoding="utf-8") as table:
            assert "," in table.readline()
            assert table.readline()

    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest["compression"]["enabled"] is True
    assert manifest["compression"]["type"] == "zstd"


def test_nyctaxi_benchmark_supports_compressed_generation(tmp_path, monkeypatch):
    def source_unreachable(url, destination, **kwargs):
        raise OSError("trip data source is not reachable from unit tests")

    monkeypatch.setattr("benchbox.core.nyctaxi.downloader.download_to_file", source_unreachable)
    benchmark = NYCTaxiBenchmark(
        scale_factor=0.01,
        output_dir=tmp_path,
        year=2019,
        seed=42,
        allow_synthetic_fallback=True,
        compress_data=True,
        compression_type="zstd",
    )

    paths = benchmark.generate_data()
    assert len(paths) == 2
    assert all(path.suffix == ".zst" for path in paths)

    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest["compression"]["enabled"] is True
    assert manifest["compression"]["type"] == "zstd"
