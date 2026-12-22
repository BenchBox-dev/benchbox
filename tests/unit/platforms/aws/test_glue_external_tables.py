# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError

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
    URI = "s3://my-bucket/benchbox-data/fp/lineitem/"
    COLUMNS = [{"Name": "l_orderkey", "Type": "bigint"}]

    @classmethod
    def _client(cls, tables, columns=None):
        ClientError = pytest.importorskip("botocore.exceptions").ClientError
        client = MagicMock()

        def _get_table(DatabaseName, Name):
            if Name not in tables:
                raise ClientError({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
            table_type, location = tables[Name]
            storage = {"Location": location, "Columns": cls.COLUMNS if columns is None else columns}
            return {"Table": {"TableType": table_type, "StorageDescriptor": storage}}

        client.get_table.side_effect = _get_table
        return client

    def _register(self, adapter, client, uris):
        adapter._catalog_columns = lambda table: self.COLUMNS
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
        with patch.object(adapter, "_get_glue_client", return_value=client):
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
        client = self._client({"lineitem": ("EXTERNAL_TABLE", "s3://my-bucket/benchbox-data/old/lineitem/")})
        self._register(adapter, client, {"lineitem": self.URI})

        client.delete_table.assert_not_called()
        client.create_table.assert_not_called()
        assert client.update_table.call_args[1]["DatabaseName"] == adapter.database
        assert client.update_table.call_args[1]["TableInput"]["StorageDescriptor"]["Location"] == self.URI

    def test_managed_table_is_refused_before_any_change(self, adapter):
        client = self._client({"orders": ("MANAGED_TABLE", "s3://elsewhere/orders/")})

        with pytest.raises(ConfigurationError, match="benchbox.orders"):
            self._register(adapter, client, {"lineitem": self.URI, "orders": "s3://my-bucket/fp/orders/"})

        client.update_table.assert_not_called()
        client.create_table.assert_not_called()


class TestJobScript:
    def test_script_resolves_job_run_id(self, adapter):

        mock_s3 = MagicMock()
        with patch.object(adapter, "_get_s3_client", return_value=mock_s3):
            adapter._upload_job_script()

        body = mock_s3.put_object.call_args[1]["Body"].decode("utf-8")
        assert "'JOB_RUN_ID'" in body
        assert "args['JOB_RUN_ID']" in body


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
