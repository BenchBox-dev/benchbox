import csv

import benchbox_datagen
import pandas as pd
import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.core.nyctaxi.downloader import TripSourceUnavailable, _TripDataDownloader
from benchbox.core.nyctaxi.schema import TaxiType
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_backend import resolve_bound_backend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.fixture
def tlc_unreachable(monkeypatch):
    def _unreachable(self, url):
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", _unreachable)


def _row_count(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return sum(1 for _ in csv.reader(handle)) - 1


def test_download_failure_errors_without_opt_in_and_writes_no_synthetic_data(tmp_path, tlc_unreachable):
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path)

    with pytest.raises(TripSourceUnavailable, match=r"2019-01.*connection reset.*allow_synthetic_fallback=true"):
        benchmark.generate_data()

    assert not (tmp_path / "trips.csv").exists()
    assert not (tmp_path / MANIFEST_FILENAME).exists()


def test_opt_in_generates_library_synthetic_data_with_recorded_provenance(tmp_path, tlc_unreachable):
    benchmark = NYCTaxiBenchmark(
        scale_factor=0.01,
        output_dir=tmp_path,
        seed=7,
        allow_synthetic_fallback=True,
        taxi_types=[TaxiType.YELLOW, TaxiType.FHV],
    )

    paths = benchmark.generate_data()

    expected = benchbox_datagen.row_counts("nyctaxi", 0.01)
    assert sorted(path.name for path in paths) == ["fhv_trips.csv", "taxi_zones.csv", "trips.csv"]
    assert not (tmp_path / "green_trips.csv").exists()
    for table in ("taxi_zones", "trips", "fhv_trips"):
        assert _row_count(tmp_path / f"{table}.csv") == expected[table]

    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["generator_backend_version"] == benchbox_datagen.__version__
    assert manifest["native_seed"] == 7
    assert set(manifest["tables"]) == {"taxi_zones", "trips", "fhv_trips"}
    for table in ("trips", "fhv_trips"):
        provenance = manifest["source_provenance"][table]
        assert provenance["source"] == "synthetic"
        assert provenance["generator_version"] == benchbox_datagen.__version__
        assert provenance["promotion_eligible"] is False
    assert benchmark.get_download_stats()["source"] == "synthetic"
    assert benchmark.get_benchmark_info()["data_type"] == "synthetic"
    assert benchmark.datagen_binding.name == "benchbox-datagen"
    assert benchmark.manifest_matches_datagen_identity(manifest)


def test_synthetic_manifest_is_not_valid_for_a_run_that_did_not_opt_in(tmp_path, tlc_unreachable):
    NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True).generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)

    assert not NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path).manifest_matches_datagen_identity(manifest)


@pytest.mark.parametrize("override", [{"year": 2020}, {"months": [1, 2]}])
def test_opt_in_refuses_selections_the_library_cannot_express(tmp_path, tlc_unreachable, override):
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True, **override)

    with pytest.raises(ValueError, match="calendar year 2019 with every month"):
        benchmark.generate_data()

    assert not (tmp_path / "trips.csv").exists()


def test_reachable_source_keeps_real_data_and_legacy_provenance(tmp_path, monkeypatch):
    frame = pd.DataFrame({"VendorID": [1, 2], "PULocationID": [132, 138], "DOLocationID": [161, 230]})
    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", lambda self, url: (frame, "sha"))
    benchmark = NYCTaxiBenchmark(scale_factor=10.0, output_dir=tmp_path, months=[1], allow_synthetic_fallback=True)

    benchmark.generate_data()

    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest.get("generator_backend") in (None, "legacy")
    assert manifest["source_provenance"]["trips"]["source"] == "remote"
    assert _row_count(tmp_path / "trips.csv") == 2
    assert benchmark.datagen_binding.name == "legacy"
    assert benchmark.get_benchmark_info()["data_type"] == "real"


def test_python_synthetic_cache_from_the_removed_generator_is_rejected(tmp_path):
    legacy_manifest = {
        "source_provenance": {"trips": {"source": "synthetic", "synthetic_months": ["2019-01"]}},
    }
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True)

    assert not benchmark.manifest_matches_datagen_identity(legacy_manifest)
    assert not benchmark.manifest_matches_datagen_identity(
        {
            **legacy_manifest,
            "source_provenance": {"trips": {"source": "mixed"}},
            "generator_backend": "benchbox-datagen",
        }
    )


def test_synthetic_cache_identity_includes_the_seed_and_the_table_selection(tmp_path, tlc_unreachable):
    NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=3, allow_synthetic_fallback=True).generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)

    def benchmark(**options):
        return NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True, **options)

    assert benchmark(seed=3).manifest_matches_datagen_identity(manifest)
    assert not benchmark(seed=4).manifest_matches_datagen_identity(manifest)
    assert not benchmark(seed=3, taxi_types=[TaxiType.YELLOW, TaxiType.FHV]).manifest_matches_datagen_identity(manifest)


def test_synthetic_cache_identity_includes_year_and_months(tmp_path, tlc_unreachable):
    NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True).generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)

    for override in ({"year": 2020}, {"months": [1, 2]}):
        benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True, **override)
        assert not benchmark.manifest_matches_datagen_identity(manifest)


def test_requested_parquet_survives_the_fallback_without_a_named_backend(tmp_path, tlc_unreachable):
    config = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        options={"table_format": "parquet", "benchmark_options": {"allow_synthetic_fallback": True}},
    )
    benchmark = get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark, output_dir=tmp_path)

    paths = benchmark.generate_data()

    assert paths and {path.suffix for path in paths} == {".parquet"}
    assert not list(tmp_path.glob("*.csv*"))


def test_the_fallback_keeps_a_file_the_download_never_reached(tmp_path, tlc_unreachable):
    config = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        options={"table_format": "parquet", "benchmark_options": {"allow_synthetic_fallback": True}},
    )
    benchmark = get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark, output_dir=tmp_path)
    (tmp_path / "taxi_zones.csv").write_bytes(b"mine")

    benchmark.generate_data()

    assert (tmp_path / "taxi_zones.csv").read_bytes() == b"mine"


def test_a_failed_fallback_leaves_the_binding_unchanged(tmp_path, tlc_unreachable):
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True, year=2020)
    before = resolve_bound_backend(benchmark)

    with pytest.raises(ValueError, match="allow_synthetic_fallback generates calendar year"):
        benchmark.generate_data()

    assert resolve_bound_backend(benchmark) == before
