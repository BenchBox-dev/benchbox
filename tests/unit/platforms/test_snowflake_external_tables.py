from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox import TPCH
from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = "s3://bucket/staging"
COLUMN = re.compile(r'(\w+) ([A-Z]+(?:\(\d+(?:, ?\d+)?\))?) AS \(VALUE:"([^"]+)"::([A-Z]+(?:\(\d+(?:, ?\d+)?\))?)\)')


class _Cursor:
    def __init__(self, date_type="DATE"):
        self.date_type = date_type
        self.statements = []
        self.row = None

    def execute(self, sql, *_args):
        self.statements.append(" ".join(sql.split()))
        self.row = (self.date_type,) * sql.count("TYPEOF(") if "TYPEOF(" in sql else (3,)

    def fetchall(self):
        return []

    def fetchone(self):
        return self.row

    def close(self):
        pass


@pytest.fixture
def register():
    def run(tables, benchmark, *, cursor=None, root=ROOT, **options):
        adapter = object.__new__(SnowflakeAdapter)
        adapter.__dict__.update(
            {
                "schema": "PUBLIC",
                "database": "BENCH",
                "staging_root": root,
                "delta_table_format": "DELTA",
                "iceberg_external_volume": None,
                "iceberg_catalog": "SNOWFLAKE",
                "external_format": None,
                "requested_table_format": None,
                "logger": logging.getLogger(__name__),
                "log_operation_start": MagicMock(),
                "log_operation_complete": MagicMock(),
                "_resolve_data_files": lambda *_: SimpleNamespace(tables=tables),
                **options,
            }
        )
        cursor = cursor or _Cursor()
        run.adapter = adapter
        stats, _, _ = adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), None)
        return stats, cursor.statements

    return run


def _parquet(path, names):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({name: ["x"] for name in names}), path)
    return path


def _create_statement(statements, table):
    return next(sql for sql in statements if f"EXTERNAL TABLE {table.upper()} (" in sql)


@pytest.mark.parametrize("stored_as", [str.lower, str.upper], ids=["lower-case files", "upper-case files"])
def test_every_tpch_column_is_typed_and_read_by_its_stored_name(register, tmp_path, stored_as):
    benchmark = TPCH(scale_factor=0.01)
    schema = benchmark.get_schema()
    tables = {
        table: [_parquet(tmp_path / f"{table}.parquet", [stored_as(c["name"]) for c in spec["columns"]])]
        for table, spec in schema.items()
    }

    stats, statements = register(tables, benchmark)

    assert len(stats) == 8
    for table, spec in schema.items():
        created = COLUMN.findall(_create_statement(statements, table))
        expected_names = [column["name"].lower() for column in spec["columns"]]
        assert [name for name, *_ in created] == expected_names
        assert [stored for _, _, stored, _ in created] == [stored_as(name) for name in expected_names]
        assert all(declared == cast for _, declared, _, cast in created)
        assert [declared for _, declared, _, _ in created] == [column["type"] for column in spec["columns"]]


ORDERS = SimpleNamespace(
    get_schema=lambda: {
        "orders": {"columns": [{"name": "o_orderkey", "type": "INTEGER"}, {"name": "o_orderdate", "type": "DATE"}]}
    }
)
ORDER_COLUMNS = ["o_orderkey", "o_orderdate"]


def test_files_that_are_only_in_the_cloud_use_the_schema_names(register):
    _, statements = register({"orders": ["s3://bucket/staging/bench/orders/"]}, ORDERS)
    assert [stored for _, _, stored, _ in COLUMN.findall(_create_statement(statements, "orders"))] == ORDER_COLUMNS


def test_missing_parquet_column_is_named_before_any_table_is_created(register, tmp_path):
    cursor = _Cursor()
    with pytest.raises(ValueError, match="orders.*o_orderdate"):
        register({"orders": [_parquet(tmp_path / "orders.parquet", ["o_orderkey"])]}, ORDERS, cursor=cursor)
    assert not any("TABLE" in sql for sql in cursor.statements if sql.startswith("CREATE OR REPLACE"))


@pytest.mark.parametrize("date_type", ["INTEGER", "DECIMAL"])
def test_dates_read_as_numbers_are_an_error_not_wrong_results(register, tmp_path, date_type):
    files = {"orders": [_parquet(tmp_path / "orders.parquet", ORDER_COLUMNS)]}
    with pytest.raises(RuntimeError, match="o_orderdate.*as numbers"):
        register(files, ORDERS, cursor=_Cursor(date_type))


class _StagedCursor(_Cursor):
    def __init__(self, stage):
        super().__init__()
        self.stage = stage
        self.rows = []

    def execute(self, sql, *args):
        super().execute(sql, *args)
        self.rows = []
        inferred = re.search(r"INFER_SCHEMA\( ?LOCATION => '@[^/]+/([^']*)'", self.statements[-1])
        if inferred:
            holders = {}
            for path in sorted((self.stage / inferred[1]).rglob("*.parquet")):
                for name in pq.read_schema(path).names:
                    holders.setdefault(name, []).append(path.relative_to(self.stage).as_posix())
            self.rows = [(name, ", ".join(files)) for name, files in holders.items()]

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize(
    "second",
    [["o_orderkey"], ["o_orderkey", "order_date"], ["o_orderkey", "O_ORDERDATE"]],
    ids=["missing", "renamed", "other case"],
)
def test_a_staged_file_with_different_columns_is_named_before_the_table_is_created(register, tmp_path, second):
    _parquet(tmp_path / "bench/orders/part-0.parquet", ORDER_COLUMNS)
    _parquet(tmp_path / "bench/orders/part-1.parquet", second)
    cursor = _StagedCursor(tmp_path)

    with pytest.raises(ValueError, match="orders.*o_orderdate.*part-1.parquet") as error:
        register({"orders": ["s3://bucket/staging/bench/orders/"]}, ORDERS, cursor=cursor)

    assert "part-0" not in str(error.value)
    assert not any(sql.startswith("CREATE OR REPLACE EXTERNAL TABLE") for sql in cursor.statements)


def test_staged_files_that_match_register_even_with_extra_columns(register, tmp_path):
    _parquet(tmp_path / "bench/orders/part-0.parquet", ORDER_COLUMNS)
    _parquet(tmp_path / "bench/orders/part-1.parquet", [*reversed(ORDER_COLUMNS), "note"])

    stats, _ = register({"orders": ["s3://bucket/staging/bench/orders/"]}, ORDERS, cursor=_StagedCursor(tmp_path))

    assert stats == {"ORDERS": 3}


def test_delta_table_uses_its_data_files_and_documented_options(register, tmp_path):
    table = tmp_path / "orders"
    _parquet(table / "part-0.parquet", ORDER_COLUMNS)
    _parquet(table / "_delta_log" / "00000000000000000010.checkpoint.parquet", ["add"])

    _, statements = register({"orders": [table]}, ORDERS)

    created = _create_statement(statements, "orders")
    assert [name for name, *_ in COLUMN.findall(created)] == ORDER_COLUMNS
    for option in ("FILE_FORMAT=(TYPE=PARQUET)", "TABLE_FORMAT=DELTA", "REFRESH_ON_CREATE=FALSE", "AUTO_REFRESH=FALSE"):
        assert option in created
    assert "ALTER EXTERNAL TABLE ORDERS REFRESH" in statements


def test_each_staging_location_has_its_own_stage(register, tmp_path):
    files = {"orders": [_parquet(tmp_path / "orders.parquet", ORDER_COLUMNS)]}
    stages = {}
    for root in (ROOT, ROOT + "/", "s3://bucket/it's"):
        _, statements = register(files, ORDERS, root=root)
        name, url = re.match(r"CREATE STAGE IF NOT EXISTS (\S+) URL='(.*)'$", statements[1]).groups()
        assert f"LOCATION=@{name}/bench/orders/" in _create_statement(statements, "orders")
        stages[root] = (name, url)

    assert stages[ROOT] == stages[ROOT + "/"]
    assert stages[ROOT][0] != stages["s3://bucket/it's"][0]
    assert stages["s3://bucket/it's"][1] == "s3://bucket/it''s"


def test_a_requested_format_that_does_not_match_the_files_is_refused(register, tmp_path):
    tables = {"orders": [_parquet(tmp_path / "orders.parquet", ORDER_COLUMNS)]}
    cursor = _Cursor()

    with pytest.raises(ValueError, match="source files are parquet"):
        register(tables, ORDERS, cursor=cursor, requested_table_format="delta")

    assert not any("EXTERNAL TABLE" in sql for sql in cursor.statements)


def test_the_found_format_is_recorded(register, tmp_path):
    register({"orders": [_parquet(tmp_path / "orders.parquet", ORDER_COLUMNS)]}, ORDERS)

    assert register.adapter.external_format == "parquet"


def _iceberg(tmp_path, location):
    metadata = tmp_path / "orders" / "metadata"
    metadata.mkdir(parents=True)
    (metadata / "00001-abc.metadata.json").write_text(json.dumps({"location": location}), encoding="utf-8")
    return {"orders": [tmp_path / "orders"]}


def test_iceberg_registers_the_staged_metadata_file(register, tmp_path):
    files = _iceberg(tmp_path, f"{ROOT}/bench/orders")
    _, statements = register(files, ORDERS, iceberg_external_volume="VOL", iceberg_catalog="OBJECT_STORE")

    created = next(sql for sql in statements if "ICEBERG TABLE ORDERS" in sql)
    assert "METADATA_FILE_PATH = 'staging/bench/orders/metadata/00001-abc.metadata.json'" in created
    assert "CATALOG = 'OBJECT_STORE'" in created
    assert "BASE_LOCATION" not in created


@pytest.mark.parametrize(
    ("location", "options", "message"),
    [
        (f"{ROOT}/bench/orders", {}, "iceberg_external_volume"),
        (f"{ROOT}/bench/orders", {"iceberg_external_volume": "VOL"}, "iceberg_catalog"),
        (
            "file:///tmp/orders",
            {"iceberg_external_volume": "VOL", "iceberg_catalog": "OBJECT_STORE"},
            "file:///tmp/orders.*staging location",
        ),
    ],
)
def test_iceberg_that_cannot_be_read_is_refused(register, tmp_path, location, options, message):
    cursor = _Cursor()
    with pytest.raises(ValueError, match=message):
        register(_iceberg(tmp_path, location), ORDERS, cursor=cursor, **options)
    assert not any("ICEBERG" in sql for sql in cursor.statements)
