from __future__ import annotations

import csv
import io
import json
import re
from decimal import ROUND_HALF_EVEN, Decimal

import duckdb
import pandas as pd
import polars as pl
import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.equivalence.builders.nyctaxi import build_nyctaxi_duckdb
from benchbox.core.equivalence.cross_surface import GATES, find_cross_surface_divergences
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.core.nyctaxi.dataframe_queries.parameters import set_parameter_overrides
from benchbox.core.nyctaxi.downloader import (
    GreenTaxiDataDownloader,
    HVFHVDataDownloader,
    NYCTaxiDataDownloader,
)
from benchbox.core.nyctaxi.schema import NYC_TAXI_SCHEMA, TaxiType, get_create_tables_sql
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter, widen_decimals
from benchbox.utils.datagen_version import (
    DATA_GENERATION_VERSION,
    compute_base_constants_hash,
    describe_datagen_staleness,
)
from benchbox.utils.format_converters.parquet_converter import ParquetConverter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

TRIP_MONEY = (
    "fare_amount",
    "extra",
    "mta_tax",
    "tip_amount",
    "tolls_amount",
    "improvement_surcharge",
    "congestion_surcharge",
)
MONEY_COLUMNS = {
    "trips": (*TRIP_MONEY, "airport_fee", "total_amount"),
    "green_trips": (*TRIP_MONEY, "ehail_fee", "total_amount"),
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
ALL_TAXI_TYPES = [TaxiType.YELLOW, TaxiType.GREEN, TaxiType.HVFHV, TaxiType.FHV]
SOURCE_VALUES = [0.1 + 0.2, 2.675, -3.456, float("nan"), 36090.3]
DOWNLOADERS = [NYCTaxiDataDownloader, GreenTaxiDataDownloader, HVFHVDataDownloader]


def _column_types(sql: str, table: str) -> dict[str, str]:
    body = sql.split(f"CREATE TABLE {table} (\n", 1)[1].split("\n)", 1)[0]
    return dict(re.match(r"\s*(\w+) (.+?),?$", line).groups() for line in body.split("\n") if "PRIMARY KEY" not in line)


@pytest.mark.parametrize("dialect", ["standard", "duckdb", "postgres", "timescale", "clickhouse"])
def test_every_money_column_is_an_exact_decimal_in_table_creation(dialect: str) -> None:
    sql = get_create_tables_sql(dialect=dialect, taxi_types=ALL_TAXI_TYPES)
    for table, columns in MONEY_COLUMNS.items():
        types = _column_types(sql, table)
        assert {column: types[column].upper() for column in columns} == dict.fromkeys(columns, "DECIMAL(10,2)")


def test_duckdb_creates_every_money_column_as_decimal() -> None:
    connection = duckdb.connect()
    connection.execute(get_create_tables_sql(dialect="duckdb", taxi_types=ALL_TAXI_TYPES))
    rows = connection.execute(
        "SELECT table_name, column_name FROM information_schema.columns WHERE data_type = 'DECIMAL(10,2)'"
    ).fetchall()
    assert set(rows) == {(table, column) for table, columns in MONEY_COLUMNS.items() for column in columns}


@pytest.mark.parametrize("downloader_class", DOWNLOADERS)
def test_an_imported_amount_is_the_source_rounded_once_to_cents(downloader_class, tmp_path, monkeypatch) -> None:
    table = downloader_class._TABLE_NAME
    frame = pd.DataFrame(dict.fromkeys(MONEY_COLUMNS[table], SOURCE_VALUES))
    frame[MONEY_COLUMNS[table][0]] = [1, 2, 3, 4, 5]
    frame["trip_distance"] = 1.2345
    downloader = downloader_class(output_dir=tmp_path, scale_factor=10_000.0)
    monkeypatch.setattr(downloader, "_fetch_month_frame", lambda _url: (frame, "digest"))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["trip_id", *type(downloader)._COLUMN_PROVIDER()])
    downloader._process_parquet_file("url", writer, 0)

    rows = list(csv.DictReader(io.StringIO(buffer.getvalue())))
    for position, column in enumerate(MONEY_COLUMNS[table]):
        source = [1, 2, 3, 4, 5] if position == 0 else SOURCE_VALUES
        expected = [
            "0.00" if value != value else str(Decimal(value).quantize(Decimal("0.01"), ROUND_HALF_EVEN))
            for value in source
        ]
        assert [row[column] for row in rows] == expected, column
    if "trip_distance" in rows[0]:
        assert rows[0]["trip_distance"] == "1.2345"


@pytest.mark.parametrize("downloader_class", DOWNLOADERS)
def test_an_amount_the_source_lacks_is_written_as_zero_cents(downloader_class, tmp_path) -> None:
    downloader = downloader_class(output_dir=tmp_path)
    columns = ["trip_id", *type(downloader)._COLUMN_PROVIDER()]
    row = dict(zip(columns, next(iter(downloader._map_frame_to_rows(pd.DataFrame({"x": [1]}), 0)))))
    assert {column: row[column] for column in MONEY_COLUMNS[downloader_class._TABLE_NAME]} == dict.fromkeys(
        MONEY_COLUMNS[downloader_class._TABLE_NAME], "0.00"
    )


@pytest.mark.parametrize("downloader_class", DOWNLOADERS)
def test_a_downloaded_file_from_before_decimal_money_is_regenerated(downloader_class, tmp_path, monkeypatch) -> None:
    downloader = downloader_class(output_dir=tmp_path, months=[1], scale_factor=10.0)
    output = tmp_path / downloader.get_compressed_filename(downloader._OUTPUT_FILENAME)
    output.write_bytes(b"old floating-point rows")
    old_contract = {key: value for key, value in downloader.source_contract().items() if key != "money_type"}
    monkeypatch.setattr(downloader, "source_contract", lambda: old_contract)
    old_id = downloader.source_contract_id()
    monkeypatch.undo()
    downloader._contract_sidecar_path(output).write_text(json.dumps({"source_contract_id": old_id}))
    monkeypatch.setattr(downloader, "_process_parquet_file", lambda _url, _writer, _start: 0)

    downloader._download_and_process_trips()

    assert output.read_bytes() != b"old floating-point rows"
    assert downloader._read_persisted_contract_id(output) == downloader.source_contract_id() != old_id


def test_converted_parquet_holds_the_written_cents(tmp_path) -> None:
    columns = list(NYC_TAXI_SCHEMA["trips"]["columns"])
    row = dict.fromkeys(columns, "1")
    row.update(dict.fromkeys(("pickup_datetime", "dropoff_datetime"), "2019-01-01 00:00:00"))
    row.update(dict.fromkeys(MONEY_COLUMNS["trips"], "36090.33"))
    source = tmp_path / "trips.csv"
    source.write_text("\n".join([",".join(columns), ",".join(row.values())]) + "\n")

    result = ParquetConverter().convert([source], "trips", NYC_TAXI_SCHEMA["trips"])

    stored = pq.read_table(result.output_files[0]).to_pylist()[0]
    assert {column: stored[column] for column in MONEY_COLUMNS["trips"]} == dict.fromkeys(
        MONEY_COLUMNS["trips"], Decimal("36090.33")
    )


def test_converted_synthetic_files_hold_every_amount_as_a_decimal(tmp_path) -> None:
    benchmark = NYCTaxiBenchmark(scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True)
    tables = benchmark._generate_synthetic_tables()

    for table, columns in MONEY_COLUMNS.items():
        if table not in tables:
            continue
        converted = ParquetConverter().convert([tables[table]], table, NYC_TAXI_SCHEMA[table])
        schema = pq.read_schema(converted.output_files[0])
        assert {column: str(schema.field(column).type) for column in columns} == dict.fromkeys(
            columns, "decimal128(10, 2)"
        )


@pytest.mark.parametrize("output_format", ["parquet", "delta"])
def test_sorted_synthetic_data_keeps_decimal_money(output_format: str, tmp_path) -> None:
    layout = DataOrganizationConfig(
        table_configs={"trips": [SortColumn("pickup_datetime")]}, output_format=output_format
    )
    benchmark = NYCTaxiBenchmark(
        scale_factor=0.01, output_dir=tmp_path, allow_synthetic_fallback=True, data_organization=layout
    )

    if output_format == "delta":
        deltalake = pytest.importorskip("deltalake")
        trips = benchmark._generate_synthetic_tables()["trips"]
        rows = deltalake.DeltaTable(str(trips)).to_pyarrow_table()
    else:
        rows = pq.read_table(benchmark._generate_synthetic_tables()["trips"])
    for column in MONEY_COLUMNS["trips"]:
        assert str(rows.schema.field(column).type) == "decimal128(10, 2)"
    times = rows["pickup_datetime"].to_pylist()
    assert times and times == sorted(times)


@pytest.mark.parametrize("engine", ["expression", "datafusion"])
def test_money_totals_equal_duckdb_on_expression_engines(engine: str, tmp_path, request) -> None:
    gate = GATES["nyctaxi"]
    data = build_nyctaxi_duckdb(gate.scale_factor, tmp_path)
    request.addfinalizer(lambda: set_parameter_overrides(None))
    if engine == "expression":
        adapter = PolarsDataFrameAdapter()
        context = adapter.create_context()
    else:
        adapter = DataFusionDataFrameAdapter()
        context = adapter.create_context()
    for table in ("trips", "taxi_zones"):
        exact = data.connection.execute(f"SELECT * FROM {table}").to_arrow_table()
        frame = (
            widen_decimals(pl.from_arrow(exact).lazy())
            if engine == "expression"
            else adapter.session_ctx.from_arrow(exact)
        )
        context.register_table(table, frame)

    reference = data.connection.execute(data.reference_sql("borough-summary")).fetchall()
    assert reference and all(isinstance(row[2], Decimal) for row in reference)
    money_queries = ["trips-per-month", "borough-summary", "revenue-by-payment-type", "surcharge-revenue"]
    assert (
        find_cross_surface_divergences(
            data.connection,
            query_ids=money_queries,
            reference_sql=data.reference_sql,
            dataframe_query=data.dataframe_query,
            contexts={engine: context},
            validator=gate.build_validator(),
            backends=(engine,),
        )
        == []
    )


@pytest.mark.parametrize(("backend", "old_version"), [("legacy", 1), ("benchbox-datagen", 2)])
def test_a_manifest_from_before_decimal_money_is_stale(backend: str, old_version: int) -> None:
    manifest = {
        "benchmark": "nyctaxi",
        "data_generation_version": DATA_GENERATION_VERSION,
        "benchmark_datagen_version": old_version,
        "generator_backend": backend,
        "base_constants_hash": compute_base_constants_hash("nyctaxi", backend),
    }
    reason = describe_datagen_staleness(manifest, expected_backend=backend)
    assert reason is not None and f"datagen version {old_version}" in reason
