from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.data_loading import DataLoadingError
from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.usefixtures("chdb_probe_satisfied"),
]


class _Connection:
    def __init__(self):
        self.statements = []

    def execute(self, query, *_):
        self.statements.append(query)
        return [[0]] if query.startswith("SELECT COUNT(*)") else []

    @property
    def inserts(self):
        return [query for query in self.statements if query.startswith("INSERT")]


class _Store:
    def __init__(self):
        self.uploads = []

    def upload_file(self, path, bucket, key):
        self.uploads.append(Path(path).name)

    def bucket(self, name):
        return SimpleNamespace(
            blob=lambda blob_name: SimpleNamespace(
                upload_from_filename=lambda path: self.uploads.append(Path(path).name)
            )
        )


def _parquet(path: Path, columns: tuple[str, ...] = ("o_key", "o_total", "o_date", "o_note")) -> Path:
    values = {
        "o_key": pa.array([1], pa.int64()),
        "o_total": pa.array([Decimal("1.25")], pa.decimal128(15, 2)),
        "o_date": pa.array([date(1995, 1, 1)], pa.date32()),
        "o_note": pa.array([None], pa.string()),
    }
    pq.write_table(pa.table({name: values[name] for name in columns}), path)
    return path


def _text(path: Path) -> Path:
    path.write_text("1|a|\n", encoding="utf-8")
    return path


def _load(monkeypatch, tmp_path: Path, tables: dict, kind: str = "s3"):
    store, connection = _Store(), _Connection()
    monkeypatch.setattr(ClickHouseCloudAdapter, f"_create_{kind}_client", lambda self: store)
    url = "s3://b/p/" if kind == "s3" else "gs://b/p/"
    adapter = ClickHouseCloudAdapter(host="h", password="p", database="bench", **{f"{kind}_staging_url": url})
    adapter.load_data(SimpleNamespace(tables=tables), connection, tmp_path)
    return store, connection


@pytest.mark.parametrize("kind", ["s3", "gcs"])
def test_each_table_is_inserted_in_its_own_format(monkeypatch, tmp_path: Path, kind: str) -> None:
    tables = {
        "orders": [_parquet(tmp_path / "orders.parquet")],
        "region": [_text(tmp_path / "region.tbl")],
    }

    _, connection = _load(monkeypatch, tmp_path, tables, kind)

    orders, region = connection.inserts
    names = "o_key, o_total, o_date, o_note"
    assert orders.startswith(f"INSERT INTO orders ({names}) SELECT {names} FROM {kind}(")
    assert orders.endswith("'Parquet')")
    assert region.startswith(f"INSERT INTO region SELECT * FROM {kind}(")
    assert region.endswith("'CSVWithNames')")


def test_glob_like_parquet_names_are_inserted_file_by_file_by_column_name(monkeypatch, tmp_path: Path) -> None:
    tables = {"orders": [_parquet(tmp_path / "orders[1].parquet", ("o_date", "o_key"))]}

    _, connection = _load(monkeypatch, tmp_path, tables)

    (insert,) = connection.inserts
    assert insert.startswith("INSERT INTO orders (o_date, o_key) SELECT o_date, o_key FROM s3(")
    assert insert.endswith("'Parquet')")


def _mixed_formats(tmp_path: Path) -> list[Path]:
    return [_parquet(tmp_path / "orders.parquet"), _text(tmp_path / "orders.tbl")]


def _differing_shards(tmp_path: Path) -> list[Path]:
    return [
        _parquet(tmp_path / "orders_1.parquet"),
        _parquet(tmp_path / "orders_2.parquet", ("o_key",)),
    ]


@pytest.mark.parametrize(
    ("files", "error", "message"),
    [
        (_mixed_formats, ConfigurationError, "'orders' mixes Parquet and text.*Parquet only or text only"),
        (_differing_shards, DataLoadingError, "shards for 'orders' have different columns"),
    ],
)
def test_unloadable_table_is_refused_before_any_upload(
    monkeypatch, tmp_path: Path, files, error: type[Exception], message: str
) -> None:
    store, connection = _Store(), _Connection()
    monkeypatch.setattr(ClickHouseCloudAdapter, "_create_s3_client", lambda self: store)
    adapter = ClickHouseCloudAdapter(host="h", password="p", database="bench", s3_staging_url="s3://b/p/")
    tables = {"region": [_text(tmp_path / "region.tbl")], "orders": files(tmp_path)}

    with pytest.raises(error, match=message):
        adapter.load_data(SimpleNamespace(tables=tables), connection, tmp_path)

    assert store.uploads == []
    assert connection.inserts == []
