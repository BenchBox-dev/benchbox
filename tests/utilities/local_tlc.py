from __future__ import annotations

import shutil

import pandas as pd
import pytest

from benchbox.core.nyctaxi import downloader as module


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
