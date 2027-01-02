# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import argparse
import json
import runpy
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox import TPCH
from benchbox.core.exceptions import ConfigurationError
from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats, write_manifest
from tests.utilities.spark_row_counts import answer_row_counts

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def adapter():
    with (
        patch("benchbox.platforms.aws.glue_adapter.BOTO3_AVAILABLE", True),
        patch("benchbox.platforms.aws.glue_adapter.boto3", MagicMock()),
        patch("benchbox.platforms.aws.glue_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = MagicMock()
        from benchbox.platforms.aws import AWSGlueAdapter

        return AWSGlueAdapter(
            s3_staging_dir="s3://my-bucket/benchbox-data",
            job_role="arn:aws:iam::123456789012:role/GlueRole",
        )


def _benchmark(*tables: str) -> SimpleNamespace:
    return SimpleNamespace(tables=list(tables))


class TestCapability:
    def test_supports_external_tables(self, adapter):
        assert adapter.supports_external_tables is True

    def test_requires_s3_staging_dir(self, adapter):
        adapter.s3_staging_dir = None
        with pytest.raises(ValueError, match="staging location"):
            adapter.validate_external_table_requirements()


class TestRegisterSparkTables:
    URI = "s3://my-bucket/benchbox-data/0123456789abcdef/lineitem/"
    COLUMNS = [{"Name": "l_orderkey", "Type": "bigint"}]

    MARK = {"benchbox_managed": "true", "benchbox_benchmark": "tpch"}

    @classmethod
    def _client(cls, tables, columns=None, marked=True):
        ClientError = pytest.importorskip("botocore.exceptions").ClientError
        client = MagicMock()

        def _get_table(DatabaseName, Name):
            if Name not in tables:
                raise ClientError({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
            table_type, location = tables[Name]
            storage = {
                "Location": location,
                "Columns": cls.COLUMNS if columns is None else columns,
                "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
                "SerdeInfo": {"SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"},
            }
            parameters = {"classification": "parquet"} | (cls.MARK if marked else {})
            return {"Table": {"TableType": table_type, "StorageDescriptor": storage, "Parameters": parameters}}

        client.get_table.side_effect = _get_table
        return client

    def _register(self, adapter, client, uris):
        adapter._catalog_columns = lambda table: self.COLUMNS
        adapter._requested_benchmark = lambda manifests, table_uris: "tpch"
        with patch.object(adapter, "_get_glue_client", return_value=client):
            adapter.register_spark_tables(None, uris, "parquet")

    def test_table_registered_without_columns_is_repaired(self, adapter):
        client = self._client({"lineitem": ("EXTERNAL_TABLE", self.URI)}, columns=[])
        self._register(adapter, client, {"lineitem": self.URI})
        assert client.update_table.call_args[1]["TableInput"]["StorageDescriptor"]["Columns"] == self.COLUMNS

    def test_columns_come_from_the_parquet_file(self, adapter, tmp_path):
        pa = pytest.importorskip("pyarrow")
        pq = pytest.importorskip("pyarrow.parquet")
        table = pa.table(
            {
                "L_ORDERKEY": pa.array([1], pa.int64()),
                "l_linenumber": pa.array([1], pa.int32()),
                "l_quantity": pa.array([Decimal("1.50")], pa.decimal128(15, 2)),
                "l_shipdate": pa.array([date(2026, 1, 1)], pa.date32()),
                "l_loaded": pa.array([datetime(2026, 1, 1)], pa.timestamp("us")),
                "l_comment": ["x"],
            }
        )
        pq.write_table(table, tmp_path / "lineitem.parquet")
        client = self._client({})
        adapter._staging.stage_dataset.return_value = {"lineitem": self.URI}
        with (
            patch.object(adapter, "_get_glue_client", return_value=client),
            patch.object(adapter, "execute_query", side_effect=answer_row_counts({"lineitem": 1})),
        ):
            adapter.load_data(_benchmark("lineitem"), None, tmp_path)

        columns = client.create_table.call_args[1]["TableInput"]["StorageDescriptor"]["Columns"]
        assert [(column["Name"], column["Type"]) for column in columns] == [
            ("l_orderkey", "bigint"),
            ("l_linenumber", "int"),
            ("l_quantity", "decimal(15,2)"),
            ("l_shipdate", "date"),
            ("l_loaded", "timestamp"),
            ("l_comment", "string"),
        ]

    def test_every_tpch_table_is_registered_with_its_complete_column_list(self, adapter, tmp_path):
        duckdb = pytest.importorskip("duckdb")
        schema = TPCH(scale_factor=0.01).get_schema()
        with duckdb.connect() as db:
            for table, spec in schema.items():
                columns = ", ".join(f"NULL::{column['type']} AS {column['name']}" for column in spec["columns"])
                db.execute(f"COPY (SELECT {columns}) TO '{tmp_path / table}.parquet' (FORMAT PARQUET)")
        client = self._client({})
        adapter._staging.stage_dataset.return_value = dict.fromkeys(schema, self.URI)

        with (
            patch.object(adapter, "_get_glue_client", return_value=client),
            patch.object(adapter, "execute_query", side_effect=answer_row_counts(dict.fromkeys(schema, 1))),
        ):
            adapter.load_data(_benchmark(*schema), None, tmp_path)

        registered = {
            call.kwargs["TableInput"]["Name"]: [
                (column["Name"], column["Type"]) for column in call.kwargs["TableInput"]["StorageDescriptor"]["Columns"]
            ]
            for call in client.create_table.call_args_list
        }
        glue_type = {"INTEGER": "int", "DATE": "date", "DECIMAL(15,2)": "decimal(15,2)"}
        assert registered == {
            table: [(column["name"].lower(), glue_type.get(column["type"], "string")) for column in spec["columns"]]
            for table, spec in schema.items()
        }

    def test_absent_table_is_created_at_the_uri(self, adapter):
        client = self._client({})
        self._register(adapter, client, {"lineitem": self.URI})

        client.update_table.assert_not_called()
        assert client.create_table.call_args[1]["TableInput"]["StorageDescriptor"]["Location"] == self.URI

    def test_unchanged_location_is_kept(self, adapter):
        client = self._client({"lineitem": ("EXTERNAL_TABLE", self.URI)})
        self._register(adapter, client, {"lineitem": self.URI})

        client.update_table.assert_not_called()
        client.create_table.assert_not_called()

    def test_changed_location_is_redefined(self, adapter):
        client = self._client(
            {"lineitem": ("EXTERNAL_TABLE", "s3://my-bucket/benchbox-data/fedcba9876543210/lineitem/")}
        )
        self._register(adapter, client, {"lineitem": self.URI})

        client.delete_table.assert_not_called()
        client.create_table.assert_not_called()
        assert client.update_table.call_args[1]["DatabaseName"] == adapter.database
        assert client.update_table.call_args[1]["TableInput"]["StorageDescriptor"]["Location"] == self.URI

    def test_managed_table_is_refused_before_any_change(self, adapter):
        client = self._client({"orders": ("MANAGED_TABLE", "s3://elsewhere/orders/")})

        with pytest.raises(ConfigurationError, match="table.*orders"):
            self._register(adapter, client, {"lineitem": self.URI, "orders": "s3://my-bucket/fp/orders/"})

        client.update_table.assert_not_called()
        client.create_table.assert_not_called()

    @pytest.mark.parametrize(
        "location",
        [
            "s3://finance/lineitem/",
            "s3://my-bucket/benchbox-data-old/lineitem/",
            "s3://my-bucket/benchbox-data/finance/lineitem/",
        ],
    )
    def test_users_own_external_table_is_never_repointed(self, adapter, location):
        client = self._client({"lineitem": ("EXTERNAL_TABLE", location)}, marked=False)

        with pytest.raises(ConfigurationError, match="external table.*lineitem"):
            self._register(adapter, client, {"lineitem": self.URI})

        client.update_table.assert_not_called()
        client.create_table.assert_not_called()

    def test_marked_table_outside_the_staging_root_is_redefined(self, adapter):
        client = self._client({})
        client.get_table.side_effect = None
        client.get_table.return_value = {
            "Table": {
                "TableType": "EXTERNAL_TABLE",
                "StorageDescriptor": {"Location": "s3://other/lineitem/", "Columns": self.COLUMNS},
                "Parameters": self.MARK,
            }
        }
        self._register(adapter, client, {"lineitem": self.URI})

        client.update_table.assert_called_once()


class TestUnloadableSources:
    def _refused(self, adapter, tmp_path, match, tables=("orders",), file_format="parquet"):
        client = TestRegisterSparkTables._client({})
        with (
            patch.object(adapter, "_get_glue_client", return_value=client),
            pytest.raises(ConfigurationError, match=match),
        ):
            adapter.stage_and_register_tables(
                _benchmark(*tables), None, tmp_path, list(tables), file_format, file_format
            )

        adapter._staging.stage_dataset.assert_not_called()
        client.create_table.assert_not_called()

    def test_tbl_data_is_never_registered_as_parquet(self, adapter, tmp_path):
        (tmp_path / "orders.tbl").write_text("1|O|\n")
        self._refused(adapter, tmp_path, "--table-format parquet")

    @pytest.mark.parametrize("marker", ["_delta_log/00000000000000000000.json", "metadata/version-hint.text"])
    def test_table_format_folder_is_refused(self, adapter, tmp_path, marker):
        (tmp_path / "orders" / marker).parent.mkdir(parents=True)
        (tmp_path / "orders" / marker).write_text("1")
        self._refused(adapter, tmp_path, "Delta or Iceberg")

    @pytest.mark.parametrize("file_format", ["delta", "iceberg"])
    def test_table_format_request_is_refused(self, adapter, tmp_path, file_format):
        (tmp_path / "orders.parquet").write_bytes(b"")
        self._refused(adapter, tmp_path, "cannot register", file_format=file_format)

    def test_hive_partitioned_data_is_refused(self, adapter, tmp_path):
        pa = pytest.importorskip("pyarrow")
        pq = pytest.importorskip("pyarrow.parquet")
        (tmp_path / "orders" / "o_status=F").mkdir(parents=True)
        pq.write_table(pa.table({"o_orderkey": [1]}), tmp_path / "orders" / "o_status=F" / "part-0.parquet")
        self._refused(adapter, tmp_path, "Hive-partitioned")

    def test_unsupported_type_in_a_later_table_stops_before_upload(self, adapter, tmp_path):
        pa = pytest.importorskip("pyarrow")
        pq = pytest.importorskip("pyarrow.parquet")
        pq.write_table(pa.table({"id": [1]}), tmp_path / "lineitem.parquet")
        pq.write_table(pa.table({"items": [[1]]}), tmp_path / "orders.parquet")
        self._refused(adapter, tmp_path, "which Glue cannot hold", tables=("lineitem", "orders"))


class TestRunnerFormat:
    def test_runner_accepts_conversion_to_parquet(self, adapter):
        from benchbox.core.runner.runner import _resolve_lifecycle_table_format

        assert _resolve_lifecycle_table_format(adapter, {"table_format": "parquet"}, "native") == "parquet"


class TestJobScript:
    @pytest.mark.parametrize("case", ["rows", "ddl", "denied", "duplicate-columns"])
    def test_uploaded_driver_commits_only_after_writing_receipt(self, adapter, tmp_path, case):
        s3 = MagicMock()
        spark = MagicMock()
        job = MagicMock()
        frame = spark.sql.return_value
        frame.columns = {"ddl": [], "duplicate-columns": ["value", "value"]}.get(case, ["value"])
        frame.write.mode.return_value = frame.write
        frame.write.option.return_value = frame.write
        if case == "denied":
            frame.write.json.side_effect = PermissionError("write denied")
        query = "INSERT INTO t VALUES (7)" if case == "ddl" else "SELECT 7 AS value"
        args = {
            "JOB_NAME": "job",
            "JOB_RUN_ID": "run",
            "database": "benchbox",
            "output_path": "s3://bucket/results/",
            "query": query,
        }
        argv = ["driver.py", *(f"--{name}={value}" for name, value in args.items())]

        def resolve_options(arguments, options):
            parser = argparse.ArgumentParser()
            parser.add_argument("--JOB_RUN_ID")
            for option in options:
                parser.add_argument(f"--{option}", required=True)
            return vars(parser.parse_args(arguments[1:]))

        files = MagicMock()
        files.part_sizes.return_value = {"part.json": 12}
        files_factory = MagicMock(return_value=files)
        operations = []
        files.write_receipt.side_effect = lambda name, receipt: operations.append((name, json.loads(receipt)))
        job.commit.side_effect = lambda: operations.append("commit")

        with patch.object(adapter, "_get_s3_client", return_value=s3):
            adapter._upload_job_script()
        script = tmp_path / "driver.py"
        script.write_bytes(s3.put_object.call_args.kwargs["Body"])
        bootstrap = runpy.run_path(str(script))["bootstrap"]

        def run():
            bootstrap(
                argv, resolve_options, object, lambda _: MagicMock(spark_session=spark), lambda _: job, files_factory
            )

        if case == "denied":
            with pytest.raises(PermissionError, match="write denied"):
                run()
            assert not operations
        elif case == "duplicate-columns":
            with pytest.raises(ValueError, match="Duplicate Spark result column names"):
                run()
            assert not operations
        else:
            run()
            assert operations == [
                ("_BENCHBOX_COMPLETE", {"columns": frame.columns, "parts": {} if case == "ddl" else {"part.json": 12}}),
                "commit",
            ]
        assert [call.args[0] for call in spark.sql.call_args_list] == ["USE `benchbox`", query]
        job.init.assert_called_once_with("job", args)
        if case == "duplicate-columns":
            files_factory.assert_not_called()
        else:
            files_factory.assert_called_once_with(spark, "s3://bucket/results/run/")
        if case in {"ddl", "duplicate-columns"}:
            frame.write.mode.assert_not_called()
        else:
            frame.write.option.assert_called_once_with("timestampNTZFormat", "yyyy-MM-dd'T'HH:mm:ss.SSSSSS")
            frame.write.json.assert_called_once_with(
                "s3://bucket/results/run/",
                compression="none",
                ignoreNullFields=False,
                timestampFormat="yyyy-MM-dd'T'HH:mm:ss.SSSSSSXXX",
            )


class TestCreateExternalTables:
    def test_end_to_end_with_counts(self, adapter, tmp_path):
        staging = MagicMock()
        staging.stage_dataset.return_value = {"lineitem": "s3://my-bucket/benchbox-data/lineitem/"}
        adapter._staging = staging

        def _execute(connection, query, query_id, **kwargs):
            return {"status": "SUCCESS", "results": [{"row_count": 6000}]}

        with (
            patch.object(adapter, "register_spark_tables", return_value={}) as register,
            patch.object(adapter, "create_schema", return_value=0.0),
            patch.object(adapter, "execute_query", side_effect=_execute),
        ):
            stats, elapsed, meta = adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

        assert stats == {"lineitem": 6000}
        assert elapsed >= 0.0
        register.assert_called_once_with(None, {"lineitem": "s3://my-bucket/benchbox-data/lineitem/"}, "parquet")
        assert meta == {"table_uris": {"lineitem": "s3://my-bucket/benchbox-data/lineitem/"}}


@pytest.mark.parametrize(
    "second",
    [{"o_orderkey": [2]}, {"o_orderkey": [2], "order_date": ["x"]}],
    ids=["missing", "renamed"],
)
def test_a_missing_benchmark_column_is_refused_before_any_table_is_created(adapter, tmp_path, second):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    (tmp_path / "orders").mkdir()
    first = tmp_path / "orders" / "part-0.parquet"
    other = tmp_path / "orders" / "part-1.parquet"
    pq.write_table(pa.table({"O_ORDERKEY": [1], "o_orderdate": ["x"]}), first)
    pq.write_table(pa.table(second), other)
    benchmark = SimpleNamespace(
        tables=["orders"],
        get_schema=lambda: {
            "orders": {"columns": [{"name": "o_orderkey", "type": "BIGINT"}, {"name": "o_orderdate", "type": "DATE"}]}
        },
    )
    client = MagicMock()

    with patch.object(adapter, "_get_glue_client", return_value=client):
        with pytest.raises(ConfigurationError, match="orders.*part-1.parquet.*o_orderdate"):
            adapter.load_data(benchmark, None, tmp_path)

    client.create_table.assert_not_called()


@pytest.mark.parametrize(
    ("row", "dialect"),
    [
        ("1|2\n", {"csv_delimiter": "|"}),
        ("1,\n", {"csv_delimiter": ",", "csv_null_marker": ""}),
        ("1,2,\n", {"csv_delimiter": ","}),
    ],
    ids=["pipe", "empty-null-marker", "trailing-delimiter"],
)
def test_csv_the_glue_catalog_entry_cannot_describe_is_refused_before_upload(adapter, tmp_path, row, dialect):
    _assert_lineitem_csv_is_refused_before_upload(adapter, tmp_path, row, **dialect)


def test_csv_declared_unquoted_is_refused_before_upload(adapter, tmp_path):
    row = '"1",2\n'
    metadata = {"csv_delimiter": ",", "csv_has_header": False, "csv_quote": ""}
    entry = ConvertedFileEntry(path="lineitem.csv", size_bytes=len(row), row_count=1, metadata=metadata)
    write_manifest(
        ManifestV2(benchmark="tpch", scale_factor=0.01, tables={"lineitem": TableFormats({"csv": [entry]})}),
        tmp_path / "_datagen_manifest.json",
    )

    _assert_lineitem_csv_is_refused_before_upload(adapter, tmp_path, row)


def _assert_lineitem_csv_is_refused_before_upload(adapter, tmp_path, row, **dialect):
    (tmp_path / "lineitem.csv").write_text(row, encoding="utf-8")
    adapter.requested_table_format = "csv"
    adapter._staging = MagicMock()
    adapter._staging.stage_dataset.side_effect = AssertionError("uploaded")
    schema = {"lineitem": {"columns": [{"name": "a", "type": "INTEGER"}, {"name": "b", "type": "INTEGER"}]}}
    benchmark = SimpleNamespace(tables=["lineitem"], csv_has_header=False, get_schema=lambda: schema, **dialect)

    with patch.object(adapter, "create_schema"), pytest.raises(ConfigurationError, match="Nothing was uploaded"):
        adapter.create_external_tables(benchmark, None, tmp_path)

    adapter._staging.stage_dataset.assert_not_called()
