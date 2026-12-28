import contextlib
import csv
import gzip
import os
import sqlite3

import benchbox_datagen
import pandas as pd
import pytest

from benchbox.core.flightdata.benchmark import FlightDataBenchmark
from benchbox.core.flightdata.downloader import BtsSourceUnavailable, FlightDataDownloader
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _row_count(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return sum(1 for _ in csv.reader(handle)) - 1


@pytest.fixture
def bts_unreachable(monkeypatch):
    def _unreachable(self, url):
        raise OSError("connection reset")

    monkeypatch.setattr(FlightDataDownloader, "_fetch_bts_zip", _unreachable)


def test_below_sf_point_one_generates_with_the_library(tmp_path):
    benchmark = FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=11)

    paths = benchmark.generate_data()

    expected = benchbox_datagen.row_counts("flightdata", 0.01)
    assert sorted(path.name for path in paths) == ["airlines.csv", "airports.csv", "flights.csv"]
    for table, rows in expected.items():
        assert _row_count(tmp_path / f"{table}.csv") == rows
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["native_seed"] == 11
    assert manifest["source_provenance"]["generator_version"] == benchbox_datagen.__version__
    assert benchmark.manifest_matches_datagen_identity(manifest)
    assert benchmark.datagen_binding.name == "benchbox-datagen"


def test_library_window_matches_the_benchmark_month_window(tmp_path):
    benchmark = FlightDataBenchmark(scale_factor=0.05, output_dir=tmp_path)

    benchmark.generate_data()

    flights = pd.read_csv(tmp_path / "flights.csv", usecols=["year", "month"]).drop_duplicates()
    assert sorted(zip(flights["year"], flights["month"])) == sorted(benchmark.downloader.months)
    assert load_manifest(tmp_path / MANIFEST_FILENAME)["source_provenance"]["synthetic_months"] == [
        f"{year}-{month:02d}" for year, month in benchmark.downloader.months
    ]


def test_matching_synthetic_data_is_reused_and_regenerated_on_request(tmp_path):
    FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path).generate_data()
    flights = tmp_path / "flights.csv"
    stamp = os.stat(flights).st_mtime_ns

    FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path).generate_data()
    assert os.stat(flights).st_mtime_ns == stamp

    FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, force_regenerate=True).generate_data()
    assert os.stat(flights).st_mtime_ns != stamp


def test_cache_from_another_seed_is_regenerated(tmp_path):
    FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=1).generate_data()
    before = (tmp_path / "flights.csv").read_bytes()

    FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=2).generate_data()

    assert (tmp_path / "flights.csv").read_bytes() != before
    assert load_manifest(tmp_path / MANIFEST_FILENAME)["native_seed"] == 2


def test_download_failure_errors_at_real_scales_without_opt_in(tmp_path, bts_unreachable):
    benchmark = FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path)

    with pytest.raises(BtsSourceUnavailable, match="real data is required.*allow_synthetic_fallback"):
        benchmark.generate_data()

    assert not (tmp_path / "flights.csv").exists()
    assert not (tmp_path / MANIFEST_FILENAME).exists()


def test_the_fallback_can_be_turned_on_in_the_folder_of_a_failed_download(tmp_path, bts_unreachable):
    with pytest.raises(BtsSourceUnavailable):
        FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path).generate_data()
    assert (tmp_path / "airlines.csv").is_file()

    FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path, allow_synthetic_fallback=True).generate_data()

    assert _row_count(tmp_path / "flights.csv") == benchbox_datagen.row_counts("flightdata", 0.1)["flights"]


def test_opt_in_routes_a_failed_download_to_the_library_and_never_mixes_months(tmp_path, bts_unreachable):
    benchmark = FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path, allow_synthetic_fallback=True)

    benchmark.generate_data()

    provenance = load_manifest(tmp_path / MANIFEST_FILENAME)["source_provenance"]
    assert provenance["source"] == "synthetic"
    assert provenance["months_downloaded"] == 0
    assert provenance["months_synthetic"] == benchmark.downloader.num_months == 4
    assert benchmark.get_download_stats()["total_flights"] == benchbox_datagen.row_counts("flightdata", 0.1)["flights"]
    assert benchmark.datagen_binding.name == "benchbox-datagen"


def test_fallback_output_is_not_reused_so_a_reachable_source_is_retried(tmp_path, bts_unreachable):
    FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path, allow_synthetic_fallback=True).generate_data()
    flights = tmp_path / "flights.csv"
    stamp = os.stat(flights).st_mtime_ns

    FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path, allow_synthetic_fallback=True).generate_data()

    assert os.stat(flights).st_mtime_ns != stamp


def test_a_retried_fallback_removes_its_earlier_output_in_another_codec(tmp_path, bts_unreachable):
    options = {"scale_factor": 0.1, "output_dir": tmp_path, "allow_synthetic_fallback": True}
    FlightDataBenchmark(**options, compress_data=True, compression_type="gzip").generate_data()
    (tmp_path / "flights-notes.csv.gz").write_bytes(b"written by the user")

    FlightDataBenchmark(**options).generate_data()

    assert sorted(path.name for path in tmp_path.glob("flights*")) == ["flights-notes.csv.gz", "flights.csv"]


def test_fallback_is_refused_above_the_verified_scale_so_the_download_error_surfaces(tmp_path, bts_unreachable):
    benchmark = FlightDataBenchmark(scale_factor=20.0, output_dir=tmp_path, allow_synthetic_fallback=True)

    with pytest.raises(BtsSourceUnavailable):
        benchmark.generate_data()

    assert not (tmp_path / "flights.csv").exists()


def test_cache_identity_includes_the_seed(tmp_path):
    FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=1).generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)

    assert FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=1).manifest_matches_datagen_identity(
        manifest
    )
    assert not FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=2).manifest_matches_datagen_identity(
        manifest
    )


@pytest.mark.parametrize(("codec", "suffix"), [("gzip", ".gz"), ("zstd", ".zst")])
def test_setup_database_reuses_and_loads_compressed_tables(tmp_path, codec, suffix):
    options = {
        "scale_factor": 0.01,
        "output_dir": tmp_path,
        "seed": 42,
        "compress_data": True,
        "compression_type": codec,
    }
    paths = FlightDataBenchmark(**options).generate_data()
    assert all(path.suffix == suffix for path in paths)
    stamps = {path: path.stat().st_mtime_ns for path in paths}
    repeated = FlightDataBenchmark(**options)
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        repeated.setup_database(connection)
        for table, expected in benchbox_datagen.row_counts("flightdata", 0.01).items():
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (expected,)
    assert {path: path.stat().st_mtime_ns for path in repeated.tables.values()} == stamps


def test_cached_synthetic_tables_follow_requested_compression(tmp_path):
    plain = FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=42)
    plain.generate_data()
    expected = (tmp_path / "flights.csv").read_bytes()
    compressed = FlightDataBenchmark(
        scale_factor=0.01, output_dir=tmp_path, seed=42, compress_data=True, compression_type="gzip"
    )

    assert not compressed.manifest_matches_datagen_identity(load_manifest(tmp_path / MANIFEST_FILENAME))
    compressed.generate_data()
    with gzip.open(tmp_path / "flights.csv.gz", "rb") as flights:
        assert flights.read() == expected
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert compressed.manifest_matches_datagen_identity(manifest)
    assert not plain.manifest_matches_datagen_identity(manifest)
    assert all(path.suffix == ".csv" for path in plain.generate_data())


def test_fallback_data_covers_exactly_the_months_the_queries_filter_on(tmp_path, bts_unreachable):
    benchmark = FlightDataBenchmark(scale_factor=0.1, output_dir=tmp_path, allow_synthetic_fallback=True)

    benchmark.generate_data()

    flights = pd.read_csv(tmp_path / "flights.csv", usecols=["flight_date"])
    dates = pd.to_datetime(flights["flight_date"])
    assert dates.min().date().isoformat() >= benchmark._query_start_date
    assert dates.max().date().isoformat() < benchmark._query_end_date
    assert sorted({(d.year, d.month) for d in dates}) == sorted(benchmark.downloader.months)


def test_runner_generates_the_fallback_once_and_reuses_it(tmp_path, monkeypatch):
    requests = []

    def _unreachable(self, url):
        requests.append(url)
        raise OSError("connection reset")

    monkeypatch.setattr(FlightDataDownloader, "_fetch_bts_zip", _unreachable)

    def _load(database):
        return run_benchmark_lifecycle(
            benchmark_config=BenchmarkConfig(
                name="flightdata",
                display_name="Flight Data",
                scale_factor=0.1,
                options={"benchmark_options": {"allow_synthetic_fallback": True}},
            ),
            database_config=DatabaseConfig(type="duckdb", name="duckdb"),
            system_profile=None,
            platform_config={"database_path": str(tmp_path / f"{database}.duckdb"), "force_recreate": True},
            phases=LifecyclePhases(generate=True, load=True, execute=False),
            output_root=str(tmp_path / "data"),
            enable_resource_monitoring=False,
        )

    first = _load("first")
    (path,) = (tmp_path / "data").rglob(MANIFEST_FILENAME)
    written = path.stat().st_mtime_ns
    assert requests
    requests.clear()

    second = _load("second")

    assert second.total_rows_loaded == first.total_rows_loaded > 0
    assert not requests
    assert path.stat().st_mtime_ns == written
