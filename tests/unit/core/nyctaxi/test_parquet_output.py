import shutil

import pandas as pd
import pyarrow.parquet as pq
import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.nyctaxi import downloader as module
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.core.nyctaxi.schema import NYC_TAXI_SCHEMA
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_manifest import read_source_manifest
from benchbox.utils.datagen_version import PARQUET_WRITER
from benchbox.utils.format_converters.base import ConversionOptions
from benchbox.utils.format_converters.parquet_converter import ParquetConverter
from benchbox.utils.native_datagen import PARQUET_WRITER_METADATA_KEY

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.fixture
def local_tlc(tmp_path, monkeypatch):
    source = tmp_path / "month.parquet"
    stamps = pd.to_datetime(["2019-01-01 08:00:00", "2019-01-02 09:30:15", None])
    pd.DataFrame(
        {
            "VendorID": [1, 2, None],
            "passenger_count": [1.0, 2.0, None],
            "fare_amount": [5.5, -7.25, None],
            "trip_distance": [1.25, 3.0, None],
            "store_and_fwd_flag": ["Y", "N", None],
            "tpep_pickup_datetime": stamps,
            "tpep_dropoff_datetime": stamps,
            "lpep_pickup_datetime": stamps,
            "lpep_dropoff_datetime": stamps,
            "pickup_datetime": stamps,
            "dropoff_datetime": stamps,
            "hvfhs_license_num": ["HV0003", "HV0005", None],
            "dispatching_base_num": ["B02510", "B02764", None],
            "SR_Flag": [1.0, None, None],
        }
    ).to_parquet(source)
    monkeypatch.setattr(module, "download_to_file", lambda _url, path, **_kw: shutil.copyfile(source, path))
    monkeypatch.setattr(module, "PINNED_SOURCE_SHA256", {})


def test_row_groups_span_months(tmp_path, local_tlc, monkeypatch):
    monkeypatch.setattr(module, "PARQUET_ROW_GROUP_ROWS", 4)
    monkeypatch.setattr(module, "PARQUET_SLICE_ROWS", 2)
    downloader = module.NYCTaxiDataDownloader(months=[1, 2, 3], output_dir=tmp_path / "out", scale_factor=100.0)
    downloader.parquet_codec = "zstd"

    metadata = pq.read_metadata(downloader.download()["trips"])

    assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [4, 4, 1]
    assert metadata.metadata[PARQUET_WRITER_METADATA_KEY] == PARQUET_WRITER.encode()


def _converted(csv_path, table, output_dir):
    result = ParquetConverter().convert(
        [csv_path], table, NYC_TAXI_SCHEMA[table], ConversionOptions(output_dir=output_dir, has_header=True)
    )
    return pq.read_table(result.output_files[0])


@pytest.mark.parametrize(
    "downloader_class",
    [
        module.NYCTaxiDataDownloader,
        module.GreenTaxiDataDownloader,
        module.HVFHVDataDownloader,
        module.FHVDataDownloader,
    ],
)
def test_parquet_output_matches_the_csv_output(tmp_path, local_tlc, downloader_class):
    written = {}
    for codec in (None, "zstd"):
        downloader = downloader_class(months=[1, 2], output_dir=tmp_path / str(codec), scale_factor=100.0)
        downloader.parquet_codec = codec
        paths = downloader.download()
        written[codec] = paths if isinstance(paths, dict) else {downloader._TABLE_NAME: paths}

    for table, csv_path in written[None].items():
        parquet_path = written["zstd"][table]
        assert parquet_path.name == f"{table}.parquet"
        assert pq.read_table(parquet_path).equals(_converted(csv_path, table, tmp_path / "converted"))


def _benchmark(output_dir, options):
    config = BenchmarkConfig(name="nyctaxi", display_name="NYC Taxi", scale_factor=0.01, options=options)
    return get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark, output_dir=output_dir)


def test_requested_parquet_download_writes_only_parquet(tmp_path, local_tlc):
    output_dir = tmp_path / "data"
    _benchmark(output_dir, {}).generate_data()
    benchmark = _benchmark(output_dir, {"table_format": "parquet", "force_regenerate": True})
    benchmark.force_regenerate = benchmark.downloader.force_redownload = True

    paths = benchmark.generate_data()

    assert {path.name for path in paths} == {"trips.parquet", "taxi_zones.parquet"}
    manifest = read_source_manifest(output_dir)
    assert set(manifest["tables"]["trips"]["formats"]) == {"parquet"}
    assert benchmark.manifest_matches_datagen_identity(manifest)
    assert not _benchmark(output_dir, {}).manifest_matches_datagen_identity(manifest)
    other_codec = {"table_format": "parquet", "table_format_compression": "snappy"}
    assert not _benchmark(output_dir, other_codec).manifest_matches_datagen_identity(manifest)


@pytest.mark.parametrize("compress_data", [False, True])
def test_second_parquet_run_reuses_the_download(tmp_path, local_tlc, compress_data):
    config = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        compress_data=compress_data,
        options={"table_format": "parquet"},
    )

    def run():
        benchmark = get_benchmark_instance(config, benchmark_class=NYCTaxiBenchmark, output_dir=tmp_path)
        return _ensure_data_generated(benchmark, config)

    assert run()[0]
    manifest = read_source_manifest(tmp_path)
    assert manifest["formats"] == ["parquet"]
    assert manifest["parquet_compression"] == "zstd"
    assert manifest["parquet_data_generation_identity_hash"]
    assert run() == (False, True)


def test_money_is_stored_as_integers(tmp_path, local_tlc):
    downloader = module.NYCTaxiDataDownloader(months=[1], output_dir=tmp_path / "out", scale_factor=100.0)
    downloader.parquet_codec = "zstd"

    schema = pq.read_metadata(downloader.download()["trips"]).schema
    decimals = [
        column.physical_type
        for column in (schema.column(index) for index in range(len(schema)))
        if column.logical_type.type == "DECIMAL"
    ]

    assert decimals
    assert set(decimals) <= {"INT32", "INT64"}


def test_parquet_from_another_writer_is_not_reusable(tmp_path, local_tlc):
    downloader = module.NYCTaxiDataDownloader(months=[1], output_dir=tmp_path / "out", scale_factor=100.0)
    downloader.parquet_codec = "zstd"
    path = downloader.download()["trips"]
    assert downloader._has_requested_layout(path)

    pq.write_table(pq.read_table(path).replace_schema_metadata(), path, compression="zstd")

    assert not downloader._has_requested_layout(path)


def test_switching_to_parquet_removes_the_csv_and_its_contract(tmp_path, local_tlc):
    output_dir = tmp_path / "data"
    config = BenchmarkConfig(name="nyctaxi", display_name="NYC Taxi", scale_factor=0.01)
    _ensure_data_generated(_benchmark(output_dir, {}), config)
    parquet = BenchmarkConfig(
        name="nyctaxi",
        display_name="NYC Taxi",
        scale_factor=0.01,
        options={"table_format": "parquet", "force_regenerate": True},
    )

    _ensure_data_generated(
        get_benchmark_instance(parquet, benchmark_class=NYCTaxiBenchmark, output_dir=output_dir), parquet
    )

    assert not list(output_dir.glob("*.csv*"))
    assert not (output_dir / "_trips_source_contract.json").exists()
