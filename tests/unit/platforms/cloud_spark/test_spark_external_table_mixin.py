# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.external_tables import SparkExternalTableMixin
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from benchbox.platforms.base.dataset_upload import MARKER_FILENAME

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class StubSparkAdapter(SparkExternalTableMixin):
    def __init__(self, **overrides):
        self.platform_name = "stub-spark"
        self.database = "benchbox"
        self.s3_staging_dir = "s3://bucket/staging"
        self.requested_table_format = None
        self.table_format = "parquet"
        self.force_upload = False
        self._staging = MagicMock()
        self._staging.stage_dataset.side_effect = lambda tables, *args, **kwargs: {
            table: f"s3://bucket/staging/0123456789abcdef/{table}/" for table in tables
        }
        self._staging.config.uri = "s3://bucket/staging"
        self._staging.list_stored_files.side_effect = lambda fingerprint: {f"{fingerprint}/{MARKER_FILENAME}": None}
        self._staging.read_file.side_effect = _manifest
        self.ddl: list[str] = []
        self.existing: list[dict[str, str]] = []
        self.lookup_status = "SUCCESS"
        self.counts: dict[str, int] = {}
        self.schema_created = False
        for key, value in overrides.items():
            setattr(self, key, value)

    def create_schema(self, benchmark, connection):
        self.schema_created = True
        return 0.0

    def execute_query(self, connection, query, query_id, **kwargs):
        if query_id == "spark-table-lookup":
            return {"status": self.lookup_status, "results": self.existing}
        table = query_id.replace("external-count-", "")
        return {"status": "SUCCESS", "results": [{"row_count": self.counts.get(table, 0)}]}

    def _run_spark_ddl(self, statement):
        self.ddl.append(statement)


def _manifest(marker: str) -> bytes:
    manifest = {"version": 1, "fingerprint": marker.partition("/")[0], "benchmark": "tpch"}
    return json.dumps(manifest | {"tables": {name: {"files": {}} for name in ("lineitem", "orders")}}).encode()


def _create(table: str, file_format: str = "PARQUET") -> str:
    location = f"s3://bucket/staging/0123456789abcdef/{table}/"
    return f"CREATE TABLE benchbox.{table} USING {file_format} LOCATION '{location}'"


def _existing(table: str, kind: str = "EXTERNAL", location: str | None = None) -> dict[str, str]:
    location = location or f"s3://bucket/staging/0123456789abcdef/{table}"
    information = f"Database: benchbox\nTable: {table}\nType: {kind}\nProvider: parquet\nLocation: {location}\n"
    return {"tableName": table, "information": information}


def _benchmark(*tables: str) -> SimpleNamespace:
    return SimpleNamespace(name="tpch", tables=list(tables))


class TestValidateRequirements:
    def test_raises_without_staging_root(self):
        adapter = StubSparkAdapter(s3_staging_dir=None)
        with pytest.raises(ValueError, match="staging location"):
            adapter.validate_external_table_requirements()

    def test_accepts_s3_staging_root(self):
        StubSparkAdapter(s3_staging_dir="s3://bucket/path").validate_external_table_requirements()

    def test_accepts_gcs_staging_root(self):
        adapter = StubSparkAdapter(s3_staging_dir=None)
        adapter.gcs_staging_dir = "gs://bucket/path"
        adapter.validate_external_table_requirements()


class TestTableFormat:
    def test_requested_format_wins(self):
        adapter = StubSparkAdapter(requested_table_format="CSV", table_format="parquet")
        assert adapter._external_table_format() == "csv"

    def test_falls_back_to_table_format(self):
        assert StubSparkAdapter()._external_table_format() == "parquet"

    def test_defaults_to_parquet(self):
        adapter = StubSparkAdapter(requested_table_format=None, table_format=None)
        assert adapter._external_table_format() == "parquet"

    def test_rejects_unknown_format(self):
        adapter = StubSparkAdapter(requested_table_format="excel")
        with pytest.raises(ConfigurationError, match="Unsupported external table format"):
            adapter._external_table_format()


class TestRegisterHook:
    def test_default_hook_is_not_implemented(self):
        adapter = SparkExternalTableMixin()
        with pytest.raises(NotImplementedError, match="_run_spark_ddl"):
            adapter._run_spark_ddl("DROP TABLE t")


class TestCreateExternalTables:
    def test_fresh_upload_registers_and_counts(self, tmp_path: Path):
        adapter = StubSparkAdapter(counts={"lineitem": 6000, "orders": 1500})
        stats, elapsed, meta = adapter.create_external_tables(_benchmark("lineitem", "orders"), None, tmp_path)

        assert stats == {"lineitem": 6000, "orders": 1500}
        assert elapsed >= 0.0
        assert adapter.schema_created is True
        adapter._staging.stage_dataset.assert_called_once()
        assert adapter.ddl == [_create("lineitem"), _create("orders")]
        assert meta == {
            "table_uris": {
                "lineitem": "s3://bucket/staging/0123456789abcdef/lineitem/",
                "orders": "s3://bucket/staging/0123456789abcdef/orders/",
            }
        }

    def test_external_table_at_the_same_location_is_kept(self, tmp_path: Path):
        adapter = StubSparkAdapter(counts={"lineitem": 42}, existing=[_existing("lineitem")])

        stats, _, _ = adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

        assert stats == {"lineitem": 42}
        assert adapter.ddl == []

    def test_external_table_elsewhere_is_dropped_and_recreated(self, tmp_path: Path):
        adapter = StubSparkAdapter(
            existing=[_existing("lineitem", location="s3://bucket/staging/fedcba9876543210/lineitem")]
        )

        adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

        assert adapter.ddl == ["DROP TABLE benchbox.lineitem", _create("lineitem")]

    @pytest.mark.parametrize(
        "location",
        [
            "s3://finance/orders",
            "s3://bucket/orders",
            "s3://bucket/staging2/fp/orders",
            "s3://other/staging/0123456789abcdef/orders",
        ],
    )
    def test_external_table_outside_the_staging_location_is_refused(self, tmp_path: Path, location: str):
        adapter = StubSparkAdapter(existing=[_existing("orders", location=location)])

        with pytest.raises(ConfigurationError, match="will not replace the external table.*orders"):
            adapter.create_external_tables(_benchmark("lineitem", "orders"), None, tmp_path)

        assert adapter.ddl == []

    def test_managed_table_is_refused_before_any_ddl(self, tmp_path: Path):
        adapter = StubSparkAdapter(existing=[_existing("orders", kind="MANAGED")])

        with pytest.raises(ConfigurationError, match="benchbox.orders"):
            adapter.create_external_tables(_benchmark("lineitem", "orders"), None, tmp_path)

        assert adapter.ddl == []

    def test_escaped_show_output_is_understood(self, tmp_path: Path):
        row = _existing("lineitem", kind="MANAGED")["information"].replace("\n", "\\n")
        adapter = StubSparkAdapter(existing=[{"output": f"|benchbox|lineitem|false|{row}|"}])

        with pytest.raises(ConfigurationError, match="benchbox.lineitem"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

    def test_failed_lookup_stops_before_any_ddl(self, tmp_path: Path):
        adapter = StubSparkAdapter(lookup_status="FAILED", existing=[_existing("lineitem")])

        with pytest.raises(ConfigurationError, match="no table was changed"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

        assert adapter.ddl == []

    def test_missing_source_dir_raises(self, tmp_path: Path):
        adapter = StubSparkAdapter()
        with pytest.raises(ConfigurationError, match="Source directory not found"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path / "absent")

    def test_missing_staging_client_raises(self, tmp_path: Path):
        adapter = StubSparkAdapter(_staging=None)
        with pytest.raises(ConfigurationError, match="staging client"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

    def test_missing_staging_root_raises(self, tmp_path: Path):
        adapter = StubSparkAdapter(s3_staging_dir=None)
        with pytest.raises(ValueError, match="staging location"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

    def test_empty_table_list_raises(self, tmp_path: Path):
        adapter = StubSparkAdapter()
        with pytest.raises(ConfigurationError, match="No benchmark tables resolved"):
            adapter.create_external_tables(_benchmark(), None, tmp_path)

    def test_stale_staged_copy_is_never_registered(self, tmp_path: Path):
        root, source = tmp_path / "staging", tmp_path / "source"
        source.mkdir()
        (source / "orders.parquet").write_bytes(b"new")
        (root / "lineitem").mkdir(parents=True)
        (root / "lineitem" / "lineitem.parquet").write_bytes(b"from an earlier dataset")
        config = StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root))
        adapter = StubSparkAdapter(counts={"lineitem": 1, "orders": 1}, _staging=LocalStaging(config))
        with pytest.raises(ConfigurationError, match="No source files found for table.*lineitem"):
            adapter.create_external_tables(_benchmark("orders", "lineitem"), None, source)
        assert adapter.ddl == []

    @pytest.mark.parametrize("requested", [None, "iceberg"])
    def test_iceberg_folders_are_refused_before_any_upload(self, requested, tmp_path: Path):
        (tmp_path / "lineitem" / "metadata").mkdir(parents=True)
        (tmp_path / "lineitem" / "metadata" / "v1.metadata.json").write_text("{}")
        adapter = StubSparkAdapter(requested_table_format=requested)
        with pytest.raises(ConfigurationError, match="Iceberg tables are not supported"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)
        with pytest.raises(ConfigurationError, match="Iceberg tables are not supported"):
            adapter.stage_and_register_tables(
                _benchmark("lineitem"), None, tmp_path, ["lineitem"], "parquet", "parquet"
            )
        adapter._staging.stage_dataset.assert_not_called()
        assert adapter.ddl == []
        assert adapter.schema_created is False

    def test_records_external_format(self, tmp_path: Path):
        adapter = StubSparkAdapter(counts={"lineitem": 1})
        adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)
        assert adapter.external_format == "parquet"

    def test_tbl_sources_without_request_raise(self, tmp_path: Path):
        adapter = StubSparkAdapter(counts={"lineitem": 1})
        (tmp_path / "lineitem.tbl").write_text("1|a|\n")
        with pytest.raises(ConfigurationError, match="TBL"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

    def test_explicit_format_mismatch_raises(self, tmp_path: Path):
        adapter = StubSparkAdapter(requested_table_format="parquet")
        (tmp_path / "lineitem.tbl").write_text("1|a|\n")
        with pytest.raises(ConfigurationError, match="does not match"):
            adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)

    def test_parquet_sources_adopted_over_configured_default(self, tmp_path: Path):
        adapter = StubSparkAdapter(counts={"lineitem": 5}, table_format="csv")
        (tmp_path / "lineitem.parquet").write_bytes(b"PAR1")
        stats, _, _ = adapter.create_external_tables(_benchmark("lineitem"), None, tmp_path)
        assert stats == {"lineitem": 5}
        assert adapter.ddl == [_create("lineitem")]


class TestCountRows:
    def test_failed_status_raises(self, tmp_path: Path):
        adapter = StubSparkAdapter()

        def _fail(connection, query, query_id, **kwargs):
            return {"status": "FAILED", "error": "boom"}

        adapter.execute_query = _fail
        with pytest.raises(RuntimeError, match="boom"):
            adapter._count_external_table_rows(None, "lineitem")

    def test_empty_results_raise(self, tmp_path: Path):
        adapter = StubSparkAdapter()

        def _empty(connection, query, query_id, **kwargs):
            return {"status": "SUCCESS", "results": []}

        adapter.execute_query = _empty
        with pytest.raises(RuntimeError, match="no rows"):
            adapter._count_external_table_rows(None, "lineitem")

    def test_empty_row_raises(self):
        adapter = StubSparkAdapter()

        def _empty_row(connection, query, query_id, **kwargs):
            return {"status": "SUCCESS", "results": [{}]}

        adapter.execute_query = _empty_row
        with pytest.raises(RuntimeError, match="empty row"):
            adapter._count_external_table_rows(None, "lineitem")

    def test_count_sql_qualifies_with_database(self):
        assert StubSparkAdapter()._external_count_sql("lineitem") == (
            "SELECT COUNT(*) AS row_count FROM benchbox.lineitem"
        )

    def test_count_sql_without_database(self):
        adapter = StubSparkAdapter(database="")
        assert adapter._external_count_sql("lineitem") == "SELECT COUNT(*) AS row_count FROM lineitem"


class TestStagingSchemeValidation:
    def test_rejects_bare_path(self):
        adapter = StubSparkAdapter(s3_staging_dir="/tmp/staging")
        with pytest.raises(ValueError, match="supported staging URI"):
            adapter.validate_external_table_requirements()

    def test_rejects_scheme_without_bucket(self):
        adapter = StubSparkAdapter(s3_staging_dir="s3://")
        with pytest.raises(ValueError, match="bucket"):
            adapter.validate_external_table_requirements()

    def test_rejects_unknown_scheme(self):
        adapter = StubSparkAdapter(s3_staging_dir="ftp://bucket/path")
        with pytest.raises(ValueError, match="supported staging URI"):
            adapter.validate_external_table_requirements()

    def test_rejects_unconstructible_scheme(self):
        adapter = StubSparkAdapter(s3_staging_dir="hdfs://namenode:8020/data")
        with pytest.raises(ValueError, match="supported staging URI"):
            adapter.validate_external_table_requirements()

    def test_accepts_s3a_scheme(self):
        adapter = StubSparkAdapter(s3_staging_dir="s3a://bucket/data")
        adapter.validate_external_table_requirements()


class TestIdentifierValidation:
    def test_rejects_unsafe_table_name(self):
        adapter = StubSparkAdapter()
        with pytest.raises(ValueError, match="table name"):
            adapter._external_count_sql("lineitem; DROP TABLE x")

    def test_rejects_unsafe_database_name(self):
        adapter = StubSparkAdapter(database="benchbox; DROP")
        with pytest.raises(ValueError, match="database name"):
            adapter._external_count_sql("lineitem")

    def test_escapes_location_single_quote(self):
        assert StubSparkAdapter._escape_external_location("s3://b/it's") == "s3://b/it''s"


class TestAthenaStdOutCountParsing:
    def test_parses_show_text_rows(self):
        adapter = StubSparkAdapter()

        def _show_text(connection, query, query_id, **kwargs):
            return {
                "status": "SUCCESS",
                "results": [
                    {"output": "+--------+"},
                    {"output": "|row_count|"},
                    {"output": "+--------+"},
                    {"output": "|  6000  |"},
                    {"output": "+--------+"},
                ],
            }

        adapter.execute_query = _show_text
        assert adapter._count_external_table_rows(None, "lineitem") == 6000

    def test_parses_comma_formatted_count(self):
        adapter = StubSparkAdapter()

        def _comma(connection, query, query_id, **kwargs):
            return {"status": "SUCCESS", "results": [{"row_count": "6,000"}]}

        adapter.execute_query = _comma
        assert adapter._count_external_table_rows(None, "lineitem") == 6000

    def test_unparseable_text_raises(self):
        adapter = StubSparkAdapter()

        def _borders_only(connection, query, query_id, **kwargs):
            return {"status": "SUCCESS", "results": [{"output": "+------+"}, {"output": "+------+"}]}

        adapter.execute_query = _borders_only
        with pytest.raises(RuntimeError, match="no parseable integer"):
            adapter._count_external_table_rows(None, "lineitem")
