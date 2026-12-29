import csv
import json
from datetime import datetime
from decimal import Decimal

import benchbox_datagen
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.core.nyctaxi.downloader import TripSourceUnavailable, _TripDataDownloader
from benchbox.core.nyctaxi.schema import TaxiType
from benchbox.core.runner.runner import LifecyclePhases, _validate_manifest_if_present, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, resolve_bound_backend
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


def test_grouped_tips_match_sql_with_decimal_parquet_and_invalid_fares(tmp_path):
    import duckdb

    from benchbox.core.nyctaxi.dataframe_queries import get_nyctaxi_query
    from benchbox.core.nyctaxi.queries import QUERIES
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    path = tmp_path / "trips.parquet"
    money = pa.decimal128(10, 2)
    trips = pa.table(
        {
            "pickup_datetime": [datetime(2019, 1, 2, hour) for hour in (9, 9, 9, 9, 10, 10, 11)],
            "payment_type": [1, 1, 1, 1, 1, 1, 2],
            "fare_amount": pa.array([10, 5, 0, -5, None, 0, 1], type=money),
            "total_amount": pa.array([Decimal("11.01"), 6, 2, -4, 4, 6, 2], type=money),
            "tip_amount": pa.array([Decimal("1.01"), 1, 2, 1, 4, None, 1], type=money),
        }
    )
    pq.write_table(trips, path)
    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("trips", pd.read_parquet(path, dtype_backend="pyarrow"))
    revenue = get_nyctaxi_query("Q9").pandas_impl(ctx)
    tips = get_nyctaxi_query("Q11").pandas_impl(ctx)
    with duckdb.connect() as db:
        db.read_parquet(str(path)).create_view("trips")
        params = {"start_date": "2019-01-01", "end_date": "2019-01-31"}
        payments = db.execute(QUERIES["revenue-by-payment-type"]["sql"].format(**params)).fetchall()
        hours = db.execute(QUERIES["tip-analysis"]["sql"].format(**params)).fetchall()
    for row, expected in zip(revenue.itertuples(index=False), payments, strict=True):
        assert row[:4] == expected[:4]
        assert isinstance(row.total_revenue, Decimal) and isinstance(row.total_tips, Decimal)
        percentage = Decimal("15.05") if row.payment_type == 1 else Decimal("100")
        assert row.avg_tip_percentage == percentage
        assert expected[4] == pytest.approx(float(percentage), abs=1e-13)
    for row, expected in zip(tips.itertuples(index=False), hours, strict=True):
        assert row[:2] == expected[:2]
        assert row.avg_tip == Decimal(str(expected[2]))
        if expected[3] is None:
            assert pd.isna(row.avg_tip_pct)
        else:
            assert row.avg_tip_pct == Decimal("15.05")
            assert expected[3] == pytest.approx(15.05, abs=1e-13)


@pytest.mark.parametrize("query", ["Q7", "Q8", "Q16", "Q17", "Q18", "Q24"])
def test_grouped_trip_summaries_retain_fractional_cents(tmp_path, query):
    from benchbox.core.nyctaxi.dataframe_queries import get_nyctaxi_query
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    path = tmp_path / "trips.parquet"
    money = pa.decimal128(10, 2)
    trips = pa.table(
        {
            "pickup_datetime": [datetime(2019, 1, 3)] * 3,
            "pickup_location_id": [132] * 3,
            "dropoff_location_id": [2] * 3,
            "vendor_id": [1] * 3,
            "rate_code_id": [2] * 3,
            "trip_distance": [1.5, 2.5, 3.5],
            "total_amount": pa.array([Decimal("10.00"), Decimal("10.01"), None], type=money),
            "tip_amount": pa.array([Decimal("0.01"), None, Decimal("0.02")], type=money),
        }
    )
    pq.write_table(trips, path)
    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("trips", pd.read_parquet(path, dtype_backend="pyarrow"))
    zones = pd.DataFrame({"location_id": [132, 2], "zone": ["JFK", "Bay"], "borough": ["Queens", "Queens"]})
    ctx.register_table("taxi_zones", zones)
    row = get_nyctaxi_query(query).pandas_impl(ctx).iloc[0]
    assert row["pickup_count" if query == "Q24" else "trip_count"] == 3
    if query != "Q8":
        assert row.avg_fare == Decimal("10.005")
    if query in {"Q8", "Q17", "Q18"}:
        assert row.avg_tip == Decimal("0.015")
    if query in {"Q8", "Q16", "Q18", "Q24"}:
        assert row.total_revenue == Decimal("20.01")


@pytest.mark.parametrize("in_window", [True, False])
def test_taxi_daily_summary_keeps_fractional_cents_from_parquet(tmp_path, in_window):
    import duckdb

    from benchbox.core.nyctaxi.dataframe_queries import get_nyctaxi_query
    from benchbox.core.nyctaxi.queries import QUERIES
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    path = tmp_path / "trips.parquet"
    money = pa.decimal128(10, 2)
    trips = pa.table(
        {
            "pickup_datetime": [datetime(2019, 6, 15 if in_window else 16)] * 3,
            "trip_distance": [1.0, 2.0, 3.0],
            "total_amount": pa.array([Decimal("10.00"), Decimal("10.01"), None], type=money),
            "tip_amount": pa.array([Decimal("0.01"), None, Decimal("0.02")], type=money),
        }
    )
    pq.write_table(trips, path)
    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("trips", pd.read_parquet(path, dtype_backend="pyarrow"))
    actual = get_nyctaxi_query("Q23").pandas_impl(ctx).iloc[0]
    sql = QUERIES["single-day-summary"]["sql"].format(start_date="2019-06-15", end_date="2019-06-16")
    with duckdb.connect() as db:
        db.read_parquet(str(path)).create_view("trips")
        expected = db.execute(sql).fetchone()
    assert actual.trip_count == expected[0]
    if in_window:
        assert actual.total_revenue == expected[1] == Decimal("20.01")
        assert actual.avg_fare == Decimal(str(expected[3])) == Decimal("10.005")
        assert actual.avg_tip == Decimal(str(expected[4])) == Decimal("0.015")
    else:
        assert expected[1] is expected[3] is expected[4] is None
        assert pd.isna(actual.total_revenue) and pd.isna(actual.avg_fare) and pd.isna(actual.avg_tip)


@pytest.mark.parametrize("engine", ["polars", "pandas", "datafusion"])
@pytest.mark.parametrize(
    ("query", "sql_id"),
    [("Q9", "revenue-by-payment-type"), ("Q10", "fare-distribution"), ("Q11", "tip-analysis")],
)
def test_taxi_ratios_and_buckets_on_decimal_fares_match_duckdb(tmp_path, engine, query, sql_id):
    import duckdb
    import polars as pl

    from benchbox.core.nyctaxi.dataframe_queries import get_nyctaxi_query
    from benchbox.core.nyctaxi.queries import QUERIES
    from benchbox.platforms import get_dataframe_adapter

    path = tmp_path / "trips.parquet"
    money = pa.decimal128(10, 2)
    fares = ["4.98", "4.99", "5.00", "9.99", "10.00", "30.00"]
    tips = ["1.00", "0.01", "1.00", "1.00", "3.33", "10.00"]
    trips = pa.table(
        {
            "pickup_datetime": [datetime(2019, 1, 3)] * 6,
            "payment_type": [1] * 6,
            "trip_distance": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "fare_amount": pa.array([Decimal(value) for value in fares], type=money),
            "tip_amount": pa.array([Decimal(value) for value in tips], type=money),
            "total_amount": pa.array([Decimal(value) for value in fares], type=money),
        }
    )
    pq.write_table(trips, path)
    adapter = get_dataframe_adapter(f"{engine}-df")
    ctx = adapter.create_context()
    ctx.register_table("trips", adapter.read_parquet(path))
    implementation = get_nyctaxi_query(query)
    if engine == "pandas":
        rows = implementation.pandas_impl(ctx).to_dict("records")
    else:
        rows = pl.DataFrame(adapter.collect(implementation.expression_impl(ctx).native)).to_dicts()
    sql = QUERIES[sql_id]["sql"].format(start_date="2019-01-01", end_date="2019-01-31")
    with duckdb.connect() as db:
        db.read_parquet(str(path)).create_view("trips")
        expected = db.sql(sql).to_arrow_table().to_pylist()
    assert len(rows) == len(expected)
    for actual, wanted in zip(rows, expected, strict=True):
        assert actual.keys() == wanted.keys()
        for column, value in wanted.items():
            tolerance = 1e-9 if column.startswith("avg_") else 0
            assert float(actual[column]) == pytest.approx(float(value), abs=tolerance, rel=0), column


def test_native_parquet_keeps_taxi_cents_in_every_layout(tmp_path):
    partitions = {"trips": "vendor_id", "green_trips": "vendor_id", "hvfhv_trips": "shared_request_flag"}
    metered = (
        "fare_amount",
        "extra",
        "mta_tax",
        "tip_amount",
        "tolls_amount",
        "improvement_surcharge",
        "congestion_surcharge",
        "total_amount",
    )
    amounts = {
        "trips": (*metered, "airport_fee"),
        "green_trips": (*metered, "ehail_fee"),
        "hvfhv_trips": (
            "base_passenger_fare",
            "tolls",
            "bcf",
            "sales_tax",
            "congestion_surcharge",
            "airport_fee",
            "tips",
            "driver_pay",
        ),
    }
    text = tmp_path / "text"
    benchbox_datagen.write_tables("nyctaxi", 1e-7, str(text), format="tbl", seed=42, threads=1)
    references = {}
    for table in partitions:
        with (text / f"{table}.csv").open(newline="") as stream:
            references[table] = {int(row["trip_id"]): row for row in csv.DictReader(stream)}

    for label, layout in (
        ("plain", None),
        ("sorted", {table: {"sort": [{"column": "trip_id", "direction": "desc"}]} for table in partitions}),
        (
            "partitioned",
            {
                table: {"partition_by": [key], "max_partitions": 64, "hive_partitioning": True}
                for table, key in partitions.items()
            },
        ),
    ):
        files = benchbox_datagen.write_tables("nyctaxi", 1e-7, str(tmp_path / label), layout=layout, seed=42, threads=1)
        seen = {table: set() for table in partitions}
        for file in files:
            table = file.table
            if table not in references:
                continue
            parquet = pq.ParquetFile(file.path)
            money = amounts[table]
            for name in money:
                assert parquet.schema_arrow.field(name).type == pa.decimal128(10, 2)
            rows = parquet.read(columns=["trip_id", *money]).to_pylist()
            if label == "sorted":
                keys = [row["trip_id"] for row in rows]
                assert keys == sorted(keys, reverse=True)
            for row in rows:
                key = row["trip_id"]
                assert key not in seen[table]
                seen[table].add(key)
                original = references[table][key]
                if label == "partitioned":
                    column = partitions[table]
                    assert f"{column}={original[column]}/" in str(file.path).replace("\\", "/")
                for name in money:
                    assert row[name] == (Decimal(original[name]) if original[name] else None)
        assert seen == {table: set(rows) for table, rows in references.items()}


def test_download_failure_errors_without_opt_in_and_writes_no_synthetic_data(tmp_path, tlc_unreachable):
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path)

    with pytest.raises(TripSourceUnavailable, match=r"2019-01.*connection reset.*allow_synthetic_fallback=true"):
        benchmark.generate_data()

    assert not (tmp_path / "trips.csv").exists()
    assert not (tmp_path / MANIFEST_FILENAME).exists()


def test_the_fallback_can_be_turned_on_in_the_folder_of_a_failed_download(tmp_path, tlc_unreachable):
    with pytest.raises(TripSourceUnavailable):
        NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path).generate_data()
    assert (tmp_path / "taxi_zones.csv").is_file()

    NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True).generate_data()

    assert _row_count(tmp_path / "trips.csv") == benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]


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


@pytest.fixture
def tlc_requests(monkeypatch):
    requests = []

    def _unreachable(self, url):
        requests.append(url)
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", _unreachable)
    return requests


def _run_fallback(tmp_path, backend: dict, database: str = "run", **benchmark_options):
    return run_benchmark_lifecycle(
        benchmark_config=BenchmarkConfig(
            name="nyctaxi",
            display_name="NYC Taxi",
            scale_factor=0.01,
            options={
                **backend,
                "power_iterations": 1,
                "power_warmup_iterations": 0,
                "benchmark_options": {"allow_synthetic_fallback": True, **benchmark_options},
            },
        ),
        database_config=DatabaseConfig(type="duckdb", name="duckdb"),
        system_profile=None,
        platform_config={"database_path": str(tmp_path / f"{database}.duckdb"), "force_recreate": True},
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        output_root=str(tmp_path / "data"),
        enable_resource_monitoring=False,
    )


def _cached_manifest(tmp_path):
    (path,) = (tmp_path / "data").rglob(MANIFEST_FILENAME)
    return path, load_manifest(path)


@pytest.mark.parametrize("backend", [{"datagen_backend": "native"}, {}], ids=["native", "unnamed"])
def test_runner_generates_the_fallback_once_and_reuses_it(tmp_path, tlc_requests, backend):
    first = _run_fallback(tmp_path, backend)

    assert first.total_queries > 0
    assert first.successful_queries == first.total_queries
    path, _ = _cached_manifest(tmp_path)
    written = path.stat().st_mtime_ns
    assert tlc_requests
    tlc_requests.clear()

    second = _run_fallback(tmp_path, backend, database="reuse")

    assert second.successful_queries == second.total_queries == first.total_queries
    assert not tlc_requests
    assert path.stat().st_mtime_ns == written
    assert first.data_generation_hash
    assert second.data_generation_hash == first.data_generation_hash
    assert second.data_generator_backend == first.data_generator_backend == NATIVE_BACKEND_NAME


def test_runner_regenerates_the_fallback_when_the_taxi_types_change(tmp_path, tlc_requests):
    backend = {"datagen_backend": "native"}
    _run_fallback(tmp_path, backend)
    assert set(_cached_manifest(tmp_path)[1]["tables"]) == {"taxi_zones", "trips"}
    tlc_requests.clear()

    result = _run_fallback(tmp_path, backend, taxi_types=[TaxiType.YELLOW, TaxiType.FHV])

    assert result.successful_queries == result.total_queries > 0
    assert tlc_requests
    assert set(_cached_manifest(tmp_path)[1]["tables"]) == {"taxi_zones", "trips", "fhv_trips"}


@pytest.mark.parametrize("selection", [["trips"], ["fhv_trips", "taxi_zones", "trips"], ["green_trips", "trips"]])
def test_runner_refuses_a_table_selection_other_than_the_configured_one(tmp_path, tlc_unreachable, selection):
    benchmark = NYCTaxiBenchmark(
        scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True, datagen_backend="native"
    )
    benchmark.generate_data()
    config = BenchmarkConfig(name="nyctaxi", display_name="NYC Taxi", scale_factor=0.01)
    assert _validate_manifest_if_present(benchmark, config, quiet=True)[0]

    path = tmp_path / MANIFEST_FILENAME
    manifest = load_manifest(path)
    path.write_text(json.dumps({**manifest, "native_table_selection": selection}), encoding="utf-8")

    assert not _validate_manifest_if_present(benchmark, config, quiet=True)[0]
