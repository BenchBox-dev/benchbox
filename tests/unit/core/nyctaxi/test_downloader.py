# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import csv
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd
import pytest

from benchbox.core.nyctaxi.downloader import (
    TAXI_ZONES_DATA,
    NYCTaxiDataDownloader,
    TripSourceUnavailable,
)
from benchbox.utils import organized_publication as publication
from benchbox.utils.datagen_backend import DatagenBackendError

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestDownloaderConfiguration:
    def test_default_configuration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(output_dir=tmpdir)
            assert downloader.scale_factor == 1.0
            assert downloader.year == 2019
            assert downloader.months == list(range(1, 13))

    def test_scale_factor_affects_sample_rate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dl1 = NYCTaxiDataDownloader(scale_factor=1.0, output_dir=tmpdir)
            dl2 = NYCTaxiDataDownloader(scale_factor=10.0, output_dir=tmpdir)
            assert dl2.sample_rate > dl1.sample_rate

    def test_max_sample_rate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(scale_factor=1000.0, output_dir=tmpdir)
            assert downloader.sample_rate <= 1.0

    def test_custom_year(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(year=2020, output_dir=tmpdir)
            assert downloader.year == 2020

    def test_custom_months(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(months=[1, 2, 3], output_dir=tmpdir)
            assert downloader.months == [1, 2, 3]

    def test_seed_for_reproducibility(self, seed):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(seed=seed, output_dir=tmpdir)
            assert downloader.seed == seed


class TestTaxiZonesData:
    def test_has_zones(self):
        assert len(TAXI_ZONES_DATA) > 0

    def test_zone_structure(self):
        for zone in TAXI_ZONES_DATA:
            assert len(zone) == 4
            assert isinstance(zone[0], int)
            assert isinstance(zone[1], str)
            assert isinstance(zone[2], str)
            assert isinstance(zone[3], str)

    def test_popular_zones_exist(self):
        zone_ids = {z[0] for z in TAXI_ZONES_DATA}
        popular = [132, 138, 161, 162, 163, 164, 186, 230, 234, 236, 237, 239]
        for zone_id in popular:
            assert zone_id in zone_ids, f"Zone {zone_id} not in data"


class TestTaxiZonesGeneration:
    @pytest.fixture
    def downloader(self, seed):
        tmpdir = tempfile.mkdtemp()
        dl = NYCTaxiDataDownloader(
            scale_factor=0.01,
            output_dir=tmpdir,
            year=2019,
            months=[1],
            seed=seed,
        )
        yield dl
        import shutil

        shutil.rmtree(tmpdir, ignore_errors=True)

    def test_generates_taxi_zones_csv(self, downloader):
        path = downloader._generate_taxi_zones()
        assert path.exists()
        assert path.name == "taxi_zones.csv"

    def test_taxi_zones_csv_content(self, downloader):
        path = downloader._generate_taxi_zones()

        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        assert len(rows) == len(TAXI_ZONES_DATA)
        assert "location_id" in rows[0]
        assert "borough" in rows[0]
        assert "zone" in rows[0]


def _tlc_frame(rows: int = 4) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "VendorID": [1, 2, 1, 2][:rows],
            "passenger_count": [1.0, 2.0, 1.0, 3.0][:rows],
            "fare_amount": [5.5, 7.0, 9.25, 12.0][:rows],
            "tpep_pickup_datetime": pd.to_datetime(["2019-01-01 08:00:00"] * rows),
            "tpep_dropoff_datetime": pd.to_datetime(["2019-01-01 08:20:00"] * rows),
        }
    )


class TestDataDownload:
    @pytest.fixture
    def downloader(self, tmp_path, monkeypatch):
        dl = NYCTaxiDataDownloader(
            scale_factor=10.0, output_dir=tmp_path, year=2019, months=[1, 2], seed=42, force_redownload=True
        )
        monkeypatch.setattr(dl, "_fetch_month_frame", lambda url: (_tlc_frame(), f"sha-{url[-10:]}"))
        return dl

    def test_download_returns_table_files(self, downloader):
        result = downloader.download()
        assert set(result) == {"taxi_zones", "trips"}
        for table_name, path in result.items():
            assert Path(path).exists(), f"File for {table_name} not created"

    def test_download_writes_every_month_and_records_source_hashes(self, downloader):
        result = downloader.download()
        with open(result["trips"], newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert [row["trip_id"] for row in rows] == [str(i) for i in range(8)]
        provenance = downloader.get_download_stats()["source_provenance"]
        assert provenance["source"] == "remote"
        assert len(provenance["observed_sha256"]) == 2

    def test_failed_month_raises_actionable_error_and_leaves_no_partial_output(self, tmp_path, monkeypatch):
        dl = NYCTaxiDataDownloader(
            scale_factor=1.0, output_dir=tmp_path, year=2019, months=[1, 2], force_redownload=True
        )
        calls: list[str] = []

        def fetch(url: str):
            calls.append(url)
            if len(calls) == 2:
                raise OSError("connection reset")
            return _tlc_frame(), "sha"

        monkeypatch.setattr(dl, "_fetch_month_frame", fetch)
        with pytest.raises(TripSourceUnavailable, match=r"2019-02.*connection reset.*allow_synthetic_fallback=true"):
            dl.download()
        assert not (tmp_path / "trips.csv").exists()
        assert not dl._contract_sidecar_path(tmp_path / "trips.csv").exists()


class TestDownloadStats:
    def test_stats_structure(self, seed):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(
                scale_factor=1.0,
                output_dir=tmpdir,
                year=2019,
                months=[1, 2, 3],
                seed=seed,
            )
            stats = downloader.get_download_stats()

        assert "scale_factor" in stats
        assert "sample_rate" in stats
        assert "year" in stats
        assert "months" in stats

    def test_stats_values(self, seed):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(
                scale_factor=2.0,
                output_dir=tmpdir,
                year=2020,
                months=[6, 7],
                seed=seed,
            )
            stats = downloader.get_download_stats()

        assert stats["scale_factor"] == 2.0
        assert stats["year"] == 2020
        assert stats["months"] == [6, 7]


class TestSourceContractIdentity:
    def test_contract_id_stable_and_pin_sensitive(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            first = NYCTaxiDataDownloader(output_dir=tmpdir)
            second = NYCTaxiDataDownloader(output_dir=tmpdir)
            other_year = NYCTaxiDataDownloader(output_dir=tmpdir, year=2020)
        assert first.source_contract_id() == second.source_contract_id()
        assert first.source_contract_id() != other_year.source_contract_id()

    def test_stats_report_tlc_provenance_without_synthetic_months(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            stats = NYCTaxiDataDownloader(output_dir=tmpdir).get_download_stats()
        assert stats["source"] == "nyc-tlc"
        assert "synthetic_months" not in stats
        assert stats["source_provenance"]["source"] == "unknown"

    def test_cache_that_recorded_synthetic_months_is_not_reused(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            output_path = tmpdir / "trips.csv"
            output_path.write_text("x", encoding="utf-8")
            downloader = NYCTaxiDataDownloader(output_dir=tmpdir)
            downloader._write_contract_sidecar(output_path)
            sidecar = downloader._contract_sidecar_path(output_path)
            persisted = json.loads(sidecar.read_text(encoding="utf-8"))
            persisted["synthetic_months"] = ["2019-06"]
            sidecar.write_text(json.dumps(persisted), encoding="utf-8")
            assert downloader._read_persisted_contract_id(output_path) is None

    def test_stale_sidecar_detected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            output_path = tmpdir / "trips.csv.gz"
            output_path.write_text("x", encoding="utf-8")
            current = NYCTaxiDataDownloader(output_dir=tmpdir)
            current._write_contract_sidecar(output_path)
            assert current._read_persisted_contract_id(output_path) == current.source_contract_id()
            other = NYCTaxiDataDownloader(output_dir=tmpdir, year=2020)
            assert other._read_persisted_contract_id(output_path) != other.source_contract_id()

    def test_missing_sidecar_reads_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(output_dir=tmpdir)
            assert downloader._read_persisted_contract_id(Path(tmpdir) / "trips.csv.gz") is None


class TestCleanCsvValue:
    def test_integral_float_becomes_int(self):
        assert NYCTaxiDataDownloader._clean_csv_value(1.0, 0) == 1
        assert isinstance(NYCTaxiDataDownloader._clean_csv_value(1.0, 0), int)

    def test_fractional_float_kept(self):
        assert NYCTaxiDataDownloader._clean_csv_value(1.2, 0) == 1.2

    def test_nan_falls_back_to_default(self):
        assert NYCTaxiDataDownloader._clean_csv_value(float("nan"), 0) == 0
        assert NYCTaxiDataDownloader._clean_csv_value(None, 1) == 1

    def test_map_frame_normalizes_parquet_floats(self):
        import tempfile

        import pandas as pd

        frame = pd.DataFrame(
            {
                "VendorID": [1.0, 2.0],
                "passenger_count": [2.0, float("nan")],
                "congestion_surcharge": [float("nan"), 2.5],
                "fare_amount": [6.5, 7.0],
                "tpep_pickup_datetime": pd.to_datetime(["2019-01-01 08:00:00", None]),
                "store_and_fwd_flag": ["N", None],
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            downloader = NYCTaxiDataDownloader(output_dir=tmpdir)
            mapped = list(downloader._map_frame_to_rows(frame, 10))
        names = ["trip_id", *NYCTaxiDataDownloader._COLUMN_PROVIDER()]
        first = dict(zip(names, mapped[0]))
        second = dict(zip(names, mapped[1]))
        assert first["trip_id"] == 10
        assert first["vendor_id"] == 1
        assert isinstance(first["vendor_id"], int)
        assert first["passenger_count"] == 2
        assert first["congestion_surcharge"] == "0.00"
        assert first["fare_amount"] == "6.50"
        assert first["pickup_datetime"] == "2019-01-01 08:00:00"
        assert first["store_and_fwd_flag"] == "N"
        assert second["trip_id"] == 11
        assert second["passenger_count"] == 1
        assert second["congestion_surcharge"] == "2.50"
        assert second["pickup_datetime"] == ""
        assert second["store_and_fwd_flag"] == "N"
        assert first["airport_fee"] == "0.00"

    def test_parquet_ingest_maps_columns_without_row_iteration(self, tmp_path, monkeypatch):
        import csv
        import io
        import shutil

        import pandas as pd

        from benchbox.core.nyctaxi import downloader as module

        source = tmp_path / "month.parquet"
        pd.DataFrame(
            {
                "VendorID": [1, 2, 1],
                "passenger_count": [1.0, 2.0, float("nan")],
                "fare_amount": [5.5, 7.0, 9.25],
                "tpep_pickup_datetime": pd.to_datetime(["2019-01-01 08:00:00"] * 3),
            }
        ).to_parquet(source)
        monkeypatch.setattr(module, "download_to_file", lambda _url, path, **_kw: shutil.copyfile(source, path))

        def forbidden(self):
            raise AssertionError("rows must be mapped column-wise")

        monkeypatch.setattr(pd.DataFrame, "iterrows", forbidden)
        downloader = NYCTaxiDataDownloader(months=[1], output_dir=tmp_path, scale_factor=10.0)
        buffer = io.StringIO()
        written = downloader._process_parquet_file(downloader.source_contract()["urls"][0], csv.writer(buffer), 0)

        rows = list(csv.reader(io.StringIO(buffer.getvalue())))
        names = ["trip_id", *NYCTaxiDataDownloader._COLUMN_PROVIDER()]
        assert written == len(rows) == 3
        by_col = [dict(zip(names, row)) for row in rows]
        assert [row["vendor_id"] for row in by_col] == ["1", "2", "1"]
        assert [row["passenger_count"] for row in by_col] == ["1", "2", "1"]
        assert [row["fare_amount"] for row in by_col] == ["5.50", "7.00", "9.25"]
        assert by_col[0]["pickup_datetime"] == "2019-01-01 08:00:00"


def _serve_rows(monkeypatch: pytest.MonkeyPatch, version: int) -> None:
    def write(self, url, writer, start):
        writer.writerow([start, version])
        return 1

    monkeypatch.setattr(NYCTaxiDataDownloader, "_process_parquet_file", write)


def _download_version(monkeypatch: pytest.MonkeyPatch, directory: Path, version: int) -> Path:
    _serve_rows(monkeypatch, version)
    downloader = NYCTaxiDataDownloader(scale_factor=0.01, output_dir=directory, months=[1], force_redownload=True)
    return downloader.download()["trips"]


def _fail_install(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    move = publication._move_exclusive

    def fail(source, target, **kwargs):
        if source.parent.name == "output" and target.name == "trips.csv":
            raise OSError("install failed")
        return move(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_move_exclusive", fail)
        with pytest.raises(OSError, match="install failed"):
            _download_version(monkeypatch, directory, 2)


_KILLED_DOWNLOAD = """
import os
import sys
from pathlib import Path

from benchbox.core.nyctaxi.downloader import NYCTaxiDataDownloader
from benchbox.utils import organized_publication as publication

directory, when = Path(sys.argv[1]), sys.argv[2]
move = publication._move_exclusive


def write(self, url, writer, start):
    writer.writerow([start, 2])
    return 1


def stop(source, target, **kwargs):
    parked = source.name == "trips.csv" and target.name == "member"
    installed = source.parent.name == "output" and target.name == "trips.csv"
    restored = source.name == "member" and target.name == "trips.csv"
    if when == "restored" and installed:
        raise OSError("install failed")
    moved = move(source, target, **kwargs)
    if moved and {"parked": parked, "installed": installed, "restored": restored}[when]:
        os._exit(9)
    return moved


NYCTaxiDataDownloader._process_parquet_file = write
publication._move_exclusive = stop
NYCTaxiDataDownloader(scale_factor=0.01, output_dir=directory, months=[1], force_redownload=True).download()
"""


def _kill_download(directory: Path, when: str) -> None:
    command = [sys.executable, "-c", _KILLED_DOWNLOAD, str(directory), when]
    assert subprocess.run(command, timeout=180, check=False).returncode == 9


@pytest.mark.parametrize("interruption", ["parked", "installed", "rolled_back", "restored"])
def test_first_retry_replaces_an_interrupted_redownload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    path = _download_version(monkeypatch, tmp_path, 1)

    if interruption == "rolled_back":
        _fail_install(monkeypatch, tmp_path)
        assert path.read_text(encoding="utf-8").splitlines()[1] == "0,1"
    else:
        _kill_download(tmp_path, interruption)
        assert path.exists() == (interruption != "parked")

    assert _download_version(monkeypatch, tmp_path, 3) == path
    assert path.read_text(encoding="utf-8").splitlines()[1] == "0,3"
    assert not list(tmp_path.glob(".benchbox-retiring-*"))


def test_retry_succeeds_after_recovery_could_not_refresh_the_pending_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _download_version(monkeypatch, tmp_path, 1)
    _kill_download(tmp_path, "parked")

    def fail(self, name, original):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(NYCTaxiDataDownloader, "_refresh_pending_download", fail)
        with pytest.raises(OSError, match="disk full"):
            _download_version(monkeypatch, tmp_path, 2)

    assert _download_version(monkeypatch, tmp_path, 3) == path
    assert path.read_text(encoding="utf-8").splitlines()[1] == "0,3"


@pytest.mark.parametrize("change", ["content", "change_time"])
def test_retry_refuses_a_file_changed_after_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    path = _download_version(monkeypatch, tmp_path, 1)
    _fail_install(monkeypatch, tmp_path)
    if change == "content":
        path.write_text("mine", encoding="utf-8")
    else:
        before = path.stat().st_ctime_ns
        while path.stat().st_ctime_ns == before:
            path.chmod(path.stat().st_mode)
    contents = path.read_bytes()

    with pytest.raises(DatagenBackendError):
        _download_version(monkeypatch, tmp_path, 3)
    assert path.read_bytes() == contents


def test_retry_refuses_a_parked_file_changed_after_the_kill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _download_version(monkeypatch, tmp_path, 1)
    _kill_download(tmp_path, "parked")
    parked = next(tmp_path.glob(".benchbox-retiring-*/member"))
    parked.write_text("mine", encoding="utf-8")

    with pytest.raises(DatagenBackendError):
        _download_version(monkeypatch, tmp_path, 3)
    assert parked.read_text(encoding="utf-8") == "mine"
