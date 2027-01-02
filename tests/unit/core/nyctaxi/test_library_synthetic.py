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
from benchbox.core.nyctaxi import downloader as nyctaxi_downloader
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.core.nyctaxi.downloader import TripSourceUnavailable, _TripDataDownloader
from benchbox.core.nyctaxi.schema import TaxiType
from benchbox.core.runner.runner import LifecyclePhases, _validate_manifest_if_present, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError, resolve_bound_backend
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
        percentage = 15.05 if row.payment_type == 1 else 100.0
        assert row.avg_tip_percentage == pytest.approx(percentage, abs=1e-9)
        assert expected[4] == pytest.approx(percentage, abs=1e-13)
    for row, expected in zip(tips.itertuples(index=False), hours, strict=True):
        assert row[:2] == expected[:2]
        assert row.avg_tip == expected[2]
        if expected[3] is None:
            assert pd.isna(row.avg_tip_pct)
        else:
            assert row.avg_tip_pct == pytest.approx(15.05, abs=1e-9)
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
        assert row.avg_fare == 10.005
    if query in {"Q8", "Q17", "Q18"}:
        assert row.avg_tip == 0.015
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
        assert actual.avg_fare == expected[3] == 10.005
        assert actual.avg_tip == expected[4] == 0.015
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
            tolerance = 1e-9 if engine == "pandas" or column.startswith("avg_") else 0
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


def test_requested_parquet_keeps_exact_money_after_the_fallback(tmp_path, tlc_unreachable):
    config = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        options={"table_format": "parquet", "benchmark_options": {"allow_synthetic_fallback": True}},
    )
    benchmark = get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark, output_dir=tmp_path)

    paths = benchmark.generate_data()

    assert paths and {path.suffix for path in paths} == {".parquet"}
    trips = next(path for path in paths if path.name.startswith("trips"))
    assert pq.read_schema(trips).field("total_amount").type == pa.decimal128(10, 2)


def test_a_default_run_writes_only_parquet(tmp_path, tlc_unreachable):
    config = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        options={"benchmark_options": {"allow_synthetic_fallback": True}},
        test_execution_type="data_only",
    )

    run_benchmark_lifecycle(
        config,
        DatabaseConfig(type="datafusion", name="datafusion"),
        None,
        benchmark_instance=get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark),
        phases=LifecyclePhases(generate=True, load=False, execute=False),
        output_root=str(tmp_path / "data"),
        enable_resource_monitoring=False,
    )

    written = {path.suffix for path in tmp_path.rglob("*") if path.is_file() and path.suffix not in {".json", ".lock"}}
    assert written == {".parquet"}


def test_the_fallback_keeps_a_file_the_download_never_reached(tmp_path, tlc_unreachable):
    config = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        options={"table_format": "parquet", "benchmark_options": {"allow_synthetic_fallback": True}},
    )
    benchmark = get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark, output_dir=tmp_path)
    (tmp_path / "taxi_zones.parquet").write_bytes(b"mine")

    with pytest.raises(DatagenBackendError, match="taxi_zones.parquet"):
        benchmark.generate_data()

    assert (tmp_path / "taxi_zones.parquet").read_bytes() == b"mine"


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


USER_TRIPS = b"trip_id,note\n1,written by the user\n"


@pytest.fixture
def tlc_serves(monkeypatch):
    monkeypatch.setattr(
        _TripDataDownloader, "_fetch_month_frame", lambda self, url: (pd.DataFrame({"VendorID": [1] * 100}), "sha")
    )


@pytest.mark.parametrize(
    ("tlc", "options"),
    [("tlc_serves", {}), ("tlc_unreachable", {}), ("tlc_unreachable", {"allow_synthetic_fallback": True})],
    ids=["normal run", "failed download", "synthetic fallback"],
)
@pytest.mark.parametrize("name", ["trips.csv", "taxi_zones.csv"])
def test_a_file_without_evidence_is_named_and_kept(tmp_path, request, name, tlc, options):
    request.getfixturevalue(tlc)
    (tmp_path / name).write_bytes(USER_TRIPS)

    reached = tlc == "tlc_serves" or name == "trips.csv" or bool(options)
    refusal = (DatagenBackendError, name) if reached else (TripSourceUnavailable, "allow_synthetic_fallback")

    with pytest.raises(refusal[0], match=refusal[1]):
        NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, **options).generate_data()

    assert (tmp_path / name).read_bytes() == USER_TRIPS
    assert not (tmp_path / MANIFEST_FILENAME).exists()


def _downloaded_dataset_without_manifest(tmp_path):
    NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path).generate_data()
    (tmp_path / MANIFEST_FILENAME).unlink()
    (tmp_path / "taxi_zones.csv").unlink()


def test_a_failed_download_keeps_the_earlier_download(tmp_path, tlc_serves, monkeypatch):
    _downloaded_dataset_without_manifest(tmp_path)
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*trips*")}

    def unreachable(self, url):
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
    with pytest.raises(TripSourceUnavailable):
        NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, force_regenerate=True).generate_data()

    assert {path.name: path.read_bytes() for path in tmp_path.glob("*trips*")} == before


def test_the_fallback_removes_only_the_contracts_of_the_files_it_replaces(tmp_path, tlc_serves, monkeypatch):
    _downloaded_dataset_without_manifest(tmp_path)
    unrelated = tmp_path / "_mine_source_contract.json"
    unrelated.write_bytes(USER_TRIPS)

    def unreachable(self, url):
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
    NYCTaxiBenchmark(
        scale_factor=0.01, output_dir=tmp_path, force_regenerate=True, allow_synthetic_fallback=True
    ).generate_data()

    assert _row_count(tmp_path / "trips.csv") == benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]
    assert unrelated.read_bytes() == USER_TRIPS
    assert not (tmp_path / "_trips_source_contract.json").exists()


@pytest.mark.parametrize("compression", [None, "gzip", "zstd"])
def test_a_receipt_cannot_authorize_replacing_different_bytes(tmp_path, tlc_serves, compression):
    from benchbox.core.nyctaxi.downloader import GreenTaxiDataDownloader

    options = {"output_dir": tmp_path, "months": [1], "scale_factor": 0.01}
    original = GreenTaxiDataDownloader(
        **options, compress_data=compression is not None, compression_type=compression or "none"
    ).download()
    target = original if compression != "gzip" else original.with_suffix(".zst")
    target.write_bytes(USER_TRIPS)
    downloader = GreenTaxiDataDownloader(
        **options,
        force_redownload=True,
        compress_data=compression is not None,
        compression_type="zstd" if compression == "gzip" else compression or "none",
    )

    with pytest.raises(DatagenBackendError, match=target.name):
        downloader.download()

    assert target.read_bytes() == USER_TRIPS


def test_a_late_collision_is_refused_again_on_retry(tmp_path, monkeypatch, tlc_serves):
    path = tmp_path / "trips.csv"
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path)
    process = benchmark.downloader._process_parquet_file

    def collide(*args):
        path.write_bytes(USER_TRIPS)
        return process(*args)

    with monkeypatch.context() as patch:
        patch.setattr(benchmark.downloader, "_process_parquet_file", collide)
        with pytest.raises(DatagenBackendError, match="trips.csv"):
            benchmark.generate_data()

    with pytest.raises(DatagenBackendError, match="trips.csv"):
        benchmark.generate_data()

    assert path.read_bytes() == USER_TRIPS


def test_an_interrupted_fallback_does_not_reuse_synthetic_trips_as_remote(tmp_path, monkeypatch, tlc_serves):
    from benchbox.core.library_synthetic import LibrarySyntheticSource

    _downloaded_dataset_without_manifest(tmp_path)
    generate = LibrarySyntheticSource.generate

    def interrupt(*args, **kwargs):
        generate(*args, **kwargs)
        receipt = tmp_path / "_trips_source_contract.json"
        assert not receipt.exists() or "source_contract_id" not in json.loads(receipt.read_text(encoding="utf-8"))
        raise KeyboardInterrupt

    def unreachable(*args):
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
    monkeypatch.setattr(LibrarySyntheticSource, "generate", interrupt)
    benchmark = NYCTaxiBenchmark(
        scale_factor=0.01, output_dir=tmp_path, force_regenerate=True, allow_synthetic_fallback=True
    )
    with pytest.raises(KeyboardInterrupt):
        benchmark.generate_data()

    with pytest.raises(TripSourceUnavailable):
        NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path).generate_data()


def test_a_fallback_interrupted_before_replacement_keeps_proof_of_the_download(tmp_path, monkeypatch, tlc_serves):
    from benchbox.core.library_synthetic import LibrarySyntheticSource

    _downloaded_dataset_without_manifest(tmp_path)
    path = tmp_path / "trips.csv"
    before = path.read_bytes()
    fetch = _TripDataDownloader._fetch_month_frame

    def unreachable(*args):
        raise OSError("connection reset")

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
        patch.setattr(LibrarySyntheticSource, "generate", interrupt)
        benchmark = NYCTaxiBenchmark(
            scale_factor=0.01, output_dir=tmp_path, force_regenerate=True, allow_synthetic_fallback=True
        )
        with pytest.raises(KeyboardInterrupt):
            benchmark.generate_data()

    assert path.read_bytes() == before
    fetched = []

    def track_fetch(self, url):
        fetched.append(url)
        return fetch(self, url)

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", track_fetch)
    NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path).generate_data()
    assert fetched


@pytest.mark.parametrize("content", ['{"source_contract_id": "my contract"}', "not JSON"])
def test_a_sidecar_without_a_payload_is_not_overwritten(tmp_path, tlc_serves, content):
    sidecar = tmp_path / "_green_trips_source_contract.json"
    sidecar.write_text(content, encoding="utf-8")
    downloader = nyctaxi_downloader.GreenTaxiDataDownloader(output_dir=tmp_path, months=[1], scale_factor=0.01)

    with pytest.raises(DatagenBackendError, match=sidecar.name):
        downloader.download()

    assert sidecar.read_text(encoding="utf-8") == content
    assert not (tmp_path / "green_trips.csv").exists()


def test_fallback_refuses_an_unrelated_active_sidecar(tmp_path, monkeypatch, tlc_serves):
    options = {"scale_factor": 0.01, "output_dir": tmp_path, "taxi_types": [TaxiType.YELLOW, TaxiType.GREEN]}
    NYCTaxiBenchmark(**options).generate_data()
    sidecar = tmp_path / "_green_trips_source_contract.json"
    content = '{"source_contract_id": "my contract"}'
    sidecar.write_text(content, encoding="utf-8")

    def unreachable(*args):
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
    before = (tmp_path / "green_trips.csv").read_bytes()
    with pytest.raises(DatagenBackendError, match=sidecar.name):
        NYCTaxiBenchmark(**options, force_regenerate=True, allow_synthetic_fallback=True).generate_data()

    assert sidecar.read_text(encoding="utf-8") == content
    assert (tmp_path / "green_trips.csv").read_bytes() == before


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("placed", [False, True])
def test_an_interrupted_download_only_owns_the_file_it_placed(tmp_path, monkeypatch, tlc_serves, existing, placed):
    from benchbox.utils import organized_publication

    options = {"output_dir": tmp_path, "months": [1], "scale_factor": 0.01}
    path = tmp_path / "green_trips.csv"
    sidecar = tmp_path / "_green_trips_source_contract.json"
    if existing:
        nyctaxi_downloader.GreenTaxiDataDownloader(**options).download()
    previous = sidecar.read_bytes() if existing else None
    place = organized_publication._place_staged_file
    incoming = []

    def interrupt(source, target, **kwargs):
        if target == path:
            incoming.append(source.read_bytes())
            if placed:
                place(source, target, **kwargs)
            raise KeyboardInterrupt
        place(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_place_staged_file", interrupt)
        patch.setattr(
            _TripDataDownloader,
            "_fetch_month_frame",
            lambda self, url: (pd.DataFrame({"VendorID": [2] * 100}), "sha"),
        )
        with pytest.raises(KeyboardInterrupt):
            nyctaxi_downloader.GreenTaxiDataDownloader(**options, force_redownload=True).download()

    if not placed and not existing:
        path.write_bytes(incoming[0])
        with pytest.raises(DatagenBackendError, match=path.name):
            nyctaxi_downloader.GreenTaxiDataDownloader(**options, force_redownload=True).download()
        assert path.read_bytes() == incoming[0]
    else:
        if placed:
            assert path.read_bytes() == incoming[0]
        else:
            assert sidecar.read_bytes() == previous
        assert nyctaxi_downloader.GreenTaxiDataDownloader(**options, force_redownload=True).download() == path


def test_an_unrelated_pending_receipt_is_not_overwritten(tmp_path, tlc_serves):
    pending = tmp_path / "_green_trips_source_contract.pending.json"
    pending.write_bytes(USER_TRIPS)
    downloader = nyctaxi_downloader.GreenTaxiDataDownloader(output_dir=tmp_path, months=[1], scale_factor=0.01)

    with pytest.raises(DatagenBackendError, match=pending.name):
        downloader.download()

    assert pending.read_bytes() == USER_TRIPS
    assert not (tmp_path / "green_trips.csv").exists()


def test_manifest_only_fallback_keeps_proof_after_retiring_manifest(tmp_path, monkeypatch, tlc_serves):
    from benchbox.utils import organized_publication

    options = {"scale_factor": 0.01, "output_dir": tmp_path}
    NYCTaxiBenchmark(**options).generate_data()
    (tmp_path / "_trips_source_contract.json").unlink()
    path = tmp_path / "trips.csv"
    before = path.read_bytes()
    retire = organized_publication.retire_manifest

    def interrupt(*args):
        retire(*args)
        raise KeyboardInterrupt

    def unreachable(*args):
        raise OSError("connection reset")

    with monkeypatch.context() as patch:
        patch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
        patch.setattr(organized_publication, "retire_manifest", interrupt)
        with pytest.raises(KeyboardInterrupt):
            NYCTaxiBenchmark(**options, force_regenerate=True, allow_synthetic_fallback=True).generate_data()

    assert not (tmp_path / MANIFEST_FILENAME).exists()
    assert path.read_bytes() == before
    NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()


@pytest.mark.parametrize("replace_with_copy", [False, True])
@pytest.mark.parametrize("repeat_synthetic", [False, True])
def test_synthetic_payload_can_be_recovered_before_manifest_publication(
    tmp_path, monkeypatch, tlc_serves, replace_with_copy, repeat_synthetic
):
    from benchbox.utils.datagen_manifest import DataGenerationManifest

    options = {"scale_factor": 0.01, "output_dir": tmp_path}
    NYCTaxiBenchmark(**options).generate_data()
    path = tmp_path / "trips.csv"

    def unreachable(*args):
        raise OSError("connection reset")

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
        if repeat_synthetic:
            NYCTaxiBenchmark(**options, force_regenerate=True, allow_synthetic_fallback=True).generate_data()
            previous = path.read_bytes()
        patch.setattr(DataGenerationManifest, "write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            NYCTaxiBenchmark(**options, force_regenerate=True, allow_synthetic_fallback=True).generate_data()

    assert not (tmp_path / MANIFEST_FILENAME).exists()
    assert _row_count(path) == benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]
    if repeat_synthetic:
        assert path.read_bytes() == previous
    if replace_with_copy:
        copied = tmp_path / "user.csv"
        copied.write_bytes(path.read_bytes())
        copied.replace(path)
        with pytest.raises(DatagenBackendError, match="trips.csv"):
            NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()
        assert _row_count(path) == benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]
    else:
        NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()
        assert _row_count(path) != benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]


def test_pending_remote_replacement_does_not_trust_equal_receipt_or_manifest_digest(tmp_path, monkeypatch, tlc_serves):
    import os

    from benchbox.utils import organized_publication

    options = {"scale_factor": 0.01, "output_dir": tmp_path, "months": [1]}
    NYCTaxiBenchmark(**options).generate_data()
    path = tmp_path / "trips.csv"
    previous = path.read_bytes()
    stat = path.stat()
    place = organized_publication._place_staged_file

    def interrupt(source, target, **kwargs):
        place(source, target, **kwargs)
        if target == path:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_place_staged_file", interrupt)
        with pytest.raises(KeyboardInterrupt):
            NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()

    assert (tmp_path / MANIFEST_FILENAME).exists()
    assert path.read_bytes() == previous
    copied = tmp_path / "user.csv"
    copied.write_bytes(previous)
    os.utime(copied, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    copied.replace(path)
    for force in (False, True):
        with pytest.raises(DatagenBackendError, match="trips.csv"):
            NYCTaxiBenchmark(**options, force_regenerate=force).generate_data()
    assert path.read_bytes() == previous


@pytest.mark.parametrize("missing_change_time", [False, True])
def test_pending_remote_replacement_refuses_recycled_previous_inode(tmp_path, tlc_serves, missing_change_time):
    downloader = nyctaxi_downloader.GreenTaxiDataDownloader(scale_factor=0.01, output_dir=tmp_path, months=[1])
    path = downloader.download()
    digest = downloader.output_digest(path)
    assert digest is not None
    staged = tmp_path / "incoming.csv"
    staged.write_bytes(path.read_bytes())
    pending = downloader.record_pending_download(path, staged, digest, digest)
    assert downloader.verified_output_digest(path, {}) == digest

    if missing_change_time:
        pending["previous_identity"] = pending["previous_identity"][:4]
    else:
        pending["previous_identity"][-1] -= 1
    downloader._pending_download_path(path).write_text(json.dumps(pending), encoding="utf-8")
    assert downloader.verified_output_digest(path, {}) is None


def test_fallback_recovers_if_interrupted_after_clearing_incoming_receipt(tmp_path, monkeypatch, tlc_serves):
    options = {"scale_factor": 0.01, "output_dir": tmp_path}
    NYCTaxiBenchmark(**options).generate_data()
    clear = _TripDataDownloader.clear_pending_download

    def unreachable(*args):
        raise OSError("connection reset")

    def interrupt(self, path, receipt):
        clear(self, path, receipt)
        if path.name == "trips.csv":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
        patch.setattr(_TripDataDownloader, "clear_pending_download", interrupt)
        with pytest.raises(KeyboardInterrupt):
            NYCTaxiBenchmark(**options, force_regenerate=True, allow_synthetic_fallback=True).generate_data()

    path = tmp_path / "trips.csv"
    assert (tmp_path / MANIFEST_FILENAME).exists()
    assert _row_count(path) == benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]
    NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()
    assert _row_count(path) != benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]


def test_a_fallback_stopped_before_placing_trips_can_be_replaced_again_after_its_retry(
    tmp_path, monkeypatch, tlc_unreachable
):
    from benchbox.utils import organized_publication

    options = {"scale_factor": 0.01, "output_dir": tmp_path, "allow_synthetic_fallback": True}
    NYCTaxiBenchmark(**options).generate_data()
    path = tmp_path / "trips.csv"
    place = organized_publication._place_staged_file

    def stop(source, target, **kwargs):
        if target.name == path.name:
            raise KeyboardInterrupt
        place(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_place_staged_file", stop)
        with pytest.raises(KeyboardInterrupt):
            NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()
    assert not path.exists()

    for _ in range(2):
        NYCTaxiBenchmark(**options, force_regenerate=True).generate_data()
        assert _row_count(path) == benchbox_datagen.row_counts("nyctaxi", 0.01)["trips"]


@pytest.mark.parametrize("through_runner", [False, True])
@pytest.mark.parametrize("previous_compressed", [False, True])
@pytest.mark.parametrize("table", ["trips", "green_trips", "fhv_trips", "hvfhv_trips", "taxi_zones"])
def test_changed_compression_refuses_edited_previous_csv(
    tmp_path, tlc_serves, table, through_runner, previous_compressed
):
    from benchbox.core.runner.runner import _ensure_data_generated

    options = {"scale_factor": 0.01, "output_dir": tmp_path, "taxi_types": list(TaxiType)}
    earlier = NYCTaxiBenchmark(**options, compress_data=previous_compressed, compression_type="gzip")
    earlier.generate_data()
    path = earlier.tables[table]
    path.write_bytes(USER_TRIPS)
    benchmark = NYCTaxiBenchmark(**options, compress_data=not previous_compressed, compression_type="gzip")
    config = BenchmarkConfig(
        name="nyctaxi", display_name="NYC Taxi", scale_factor=0.01, options={"force_regenerate": True}
    )

    for _ in range(2):
        with pytest.raises(DatagenBackendError, match=path.name):
            if through_runner:
                _ensure_data_generated(benchmark, config)
            else:
                benchmark.generate_data()
        assert path.read_bytes() == USER_TRIPS


@pytest.mark.parametrize("edit", ["same-size", "identical-copy", "same-identity", "unchanged"])
@pytest.mark.parametrize("public_wrapper", [False, True])
def test_runner_keeps_a_previous_csv_replaced_during_download(tmp_path, monkeypatch, tlc_serves, edit, public_wrapper):
    import os

    from benchbox.core.runner.runner import _ensure_data_generated
    from benchbox.nyctaxi import NYCTaxi

    options = {"scale_factor": 0.01, "output_dir": tmp_path, "months": [1]}
    NYCTaxiBenchmark(**options).generate_data()
    path = tmp_path / "trips.csv"
    before = path.read_bytes()
    replacement = before if edit == "identical-copy" else b"x" + before[1:]
    stat = path.stat()
    fetch = _TripDataDownloader._fetch_month_frame

    def replace(self, url):
        if edit == "same-identity":
            path.write_bytes(replacement)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        elif edit != "unchanged":
            incoming = path.with_suffix(".incoming")
            incoming.write_bytes(replacement)
            incoming.replace(path)
        return fetch(self, url)

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", replace)
    benchmark_class = NYCTaxi if public_wrapper else NYCTaxiBenchmark
    benchmark = benchmark_class(**options, compress_data=True, compression_type="gzip")
    config = BenchmarkConfig(
        name="nyctaxi", display_name="NYC Taxi", scale_factor=0.01, options={"force_regenerate": True}
    )
    if edit == "unchanged":
        assert _ensure_data_generated(benchmark, config)[0]
        assert not path.exists()
    else:
        with pytest.raises(DatagenBackendError, match=path.name):
            _ensure_data_generated(benchmark, config)
        assert path.read_bytes() == replacement


def test_fallback_keeps_alternate_zones_replaced_during_download(tmp_path, monkeypatch, tlc_serves):
    options = {"scale_factor": 0.01, "output_dir": tmp_path}
    NYCTaxiBenchmark(**options).generate_data()
    zones = tmp_path / "taxi_zones.csv"
    previous = zones.read_bytes()

    def collide(*args):
        replacement = zones.with_suffix(".incoming")
        replacement.write_bytes(previous)
        replacement.replace(zones)
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", collide)
    benchmark = NYCTaxiBenchmark(**options, compress_data=True, compression_type="gzip", allow_synthetic_fallback=True)
    with pytest.raises(DatagenBackendError, match=zones.name):
        benchmark.generate_data()
    assert zones.read_bytes() == previous


def test_a_current_download_is_reused_without_hashing_or_fetching(tmp_path, monkeypatch, tlc_serves):
    options = {"output_dir": tmp_path, "months": [1], "scale_factor": 0.01}
    original = nyctaxi_downloader.GreenTaxiDataDownloader(**options).download()

    def unexpected(*args):
        pytest.fail("Reusing an unchanged download should not hash or fetch it")

    monkeypatch.setattr(nyctaxi_downloader, "file_sha256", unexpected)
    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unexpected)
    assert nyctaxi_downloader.GreenTaxiDataDownloader(**options).download() == original
