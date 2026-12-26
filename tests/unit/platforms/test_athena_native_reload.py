from __future__ import annotations

import io
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.writes = 0
        self.etags: dict[str, str] = {}

    def put(self, key: str, body: bytes) -> None:
        self.writes += 1
        self.objects[key] = body
        self.etags[key] = f"etag-{self.writes}"

    def upload_file(self, filename: str, bucket: str, key: str) -> None:
        self.put(key, Path(filename).read_bytes())

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:
        self.put(Key, Body)

    def get_object(self, Bucket: str, Key: str) -> dict:
        return {"Body": io.BytesIO(self.objects[Key])}

    def get_paginator(self, operation: str) -> FakeS3:
        return self

    def paginate(self, Bucket: str, Prefix: str) -> list[dict]:
        contents = [
            {"Key": key, "Size": len(body), "ETag": self.etags[key]}
            for key, body in sorted(self.objects.items())
            if key.startswith(Prefix)
        ]
        return [{"Contents": contents}]

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:
        for item in Delete["Objects"]:
            del self.objects[item["Key"]]
        return {}


class FakeAthena:
    def __init__(self, s3: FakeS3) -> None:
        self.s3 = s3
        self.locations: dict[str, str] = {}
        self.statements: list[str] = []
        self.result = 0

    def location(self, table: str) -> str:
        folder = "tpch_staging" if table.endswith("_staging") else "tpch"
        return self.locations.get(table, f"data/{folder}/{table.removesuffix('_staging')}/")

    def rows(self, table: str) -> list[bytes]:
        prefix = self.location(table)
        return [line for key, body in self.s3.objects.items() if key.startswith(prefix) for line in body.splitlines()]

    def execute(self, sql: str) -> None:
        self.statements.append(sql)
        if match := re.search(r"CREATE TABLE (\w+).*external_location = 's3://bucket/([^']+)'.*FROM (\w+)", sql, re.S):
            table, prefix, source = match.groups()
            if any(key.startswith(prefix) for key in self.s3.objects):
                raise RuntimeError("HIVE_PATH_ALREADY_EXISTS")
            self.locations[table] = prefix
            self.s3.put(f"{prefix}ctas-{self.s3.writes}", b"\n".join(self.rows(source)))
        elif match := re.search(r"SELECT COUNT\(\*\) FROM (\w+)", sql):
            self.result = len(self.rows(match.group(1)))

    def fetchone(self) -> tuple[int]:
        return (self.result,)

    def cursor(self) -> FakeAthena:
        return self

    def close(self) -> None:
        pass


@pytest.fixture
def modules(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with patch.dict("sys.modules", {"boto3": MagicMock(), "pyathena": MagicMock(), "pyathena.cursor": MagicMock()}):
        yield


class Loader:
    def __init__(self, tmp_path: Path, data_format: str, **config) -> None:
        from benchbox.platforms.athena import AthenaAdapter

        self.tmp_path = tmp_path
        self.s3 = FakeS3()
        self.athena = FakeAthena(self.s3)
        self.adapter = AthenaAdapter(
            s3_bucket="bucket", s3_prefix="data", database="tpch", data_format=data_format, **config
        )
        self.runs = 0

    def load(self, shards: int, rows_per_shard: int = 3) -> int:
        self.runs += 1
        directory = self.tmp_path / str(self.runs)
        directory.mkdir()
        paths = []
        for shard in range(1, shards + 1):
            path = directory / f"lineitem.tbl.{shard}"
            path.write_text("".join(f"{self.runs}|{shard}|{row}\n" for row in range(rows_per_shard)))
            paths.append(path)
        with (
            patch.object(self.adapter, "_get_s3_client", return_value=self.s3),
            patch.object(self.adapter, "_resolve_data_files", return_value={"lineitem": paths}),
            patch.object(self.adapter, "get_effective_tuning_configuration", return_value=None),
        ):
            stats, _, _ = self.adapter.load_data(MagicMock(), self.athena, directory)
        return stats["lineitem"]


@pytest.mark.parametrize(("data_format", "cleanup"), [("csv", True), ("parquet", False)])
def test_leftover_shards_stop_the_load_before_any_query(modules, tmp_path, data_format, cleanup):
    loader = Loader(tmp_path, data_format, cleanup_staging=cleanup)
    assert loader.load(4) == 12
    loader.athena.statements.clear()
    before = dict(loader.s3.objects)

    with pytest.raises(ConfigurationError, match=r"lineitem\.tbl\.[34]"):
        loader.load(2)

    assert loader.athena.statements == []
    assert loader.s3.objects == before


@pytest.mark.parametrize("data_format", ["csv", "parquet"])
def test_second_load_with_the_same_shards_gives_the_new_rows(modules, tmp_path, data_format):
    loader = Loader(tmp_path, data_format)
    assert loader.load(2) == 6

    assert loader.load(2, rows_per_shard=5) == 10


def test_second_parquet_load_with_fewer_shards_gives_only_its_rows(modules, tmp_path):
    loader = Loader(tmp_path, "parquet")
    assert loader.load(4) == 12

    assert loader.load(2) == 6


@pytest.mark.parametrize(
    ("data_format", "key"),
    [
        ("csv", "data/tpch/lineitem/foreign"),
        ("parquet", "data/tpch_staging/lineitem/foreign"),
        ("parquet", "data/tpch/lineitem/foreign"),
    ],
)
def test_foreign_file_stops_the_load_and_is_kept(modules, tmp_path, data_format, key):
    loader = Loader(tmp_path, data_format)
    loader.load(1)
    loader.s3.put(key, b"x\n")

    with pytest.raises(ConfigurationError, match="foreign"):
        loader.load(1)

    assert loader.s3.objects[key] == b"x\n"


def test_staging_cleanup_keeps_files_added_during_the_load(modules, tmp_path):
    loader = Loader(tmp_path, "parquet")
    execute = loader.athena.execute

    def execute_and_add(sql: str) -> None:
        execute(sql)
        if sql.startswith("DROP TABLE IF EXISTS lineitem_staging"):
            loader.s3.put("data/tpch_staging/lineitem/foreign", b"x\n")

    loader.athena.execute = execute_and_add
    loader.load(2)

    assert [key for key in loader.s3.objects if "_staging/" in key] == ["data/tpch_staging/lineitem/foreign"]


def test_replaced_table_file_is_not_deleted(modules, tmp_path):
    loader = Loader(tmp_path, "parquet")
    loader.load(2)
    key = next(key for key in loader.s3.objects if key.startswith("data/tpch/lineitem/"))
    loader.s3.put(key, b"rewritten\n")

    with pytest.raises(ConfigurationError):
        loader.load(2)

    assert loader.s3.objects[key] == b"rewritten\n"


@pytest.mark.parametrize("data_format", ["csv", "parquet"])
def test_row_count_mismatch_fails_the_load(modules, tmp_path, data_format):
    loader = Loader(tmp_path, data_format)
    loader.athena.fetchone = lambda: (99,)

    with pytest.raises(RuntimeError, match="Row count mismatch"):
        loader.load(2)
