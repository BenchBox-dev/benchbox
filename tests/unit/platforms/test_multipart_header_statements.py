from __future__ import annotations

import logging
import re
import types
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest

from benchbox.platforms.base.data_loading import NO_BENCHMARK, DataSource

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TOTAL_ROWS = 10
HEADER = "id|name"
PARTS = [1, 2, 4]


def _bounds(parts: int) -> list[tuple[int, int]]:
    base, extra = divmod(TOTAL_ROWS, parts)
    bounds, start = [], 0
    for index in range(parts):
        end = start + base + (1 if index < extra else 0)
        bounds.append((start, end))
        start = end
    return bounds


def native_table(tmp_path: Path, parts: int) -> tuple[list[Path], DataSource]:
    files: list[Path] = []
    for index, (start, end) in enumerate(_bounds(parts)):
        path = tmp_path / ("items.tbl" if parts == 1 else f"items.tbl.{index + 1}")
        lines = ([HEADER] if index == 0 else []) + [f"{v}|name{v}" for v in range(start + 1, end + 1)]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        files.append(path)
    metadata: dict = {"csv_delimiter": "|", "csv_has_header": True, "csv_null_marker": ""}
    if parts > 1:
        metadata["csv_file_headers"] = {path.name: index == 0 for index, path in enumerate(files)}
    return files, DataSource(source_type="manifest_v2", tables={"items": files}, table_metadata={"items": metadata})


def expected_first_rows(parts: int) -> list[int]:
    return [2] + [1] * (parts - 1) if parts > 1 else [2]


def _first_rows(sqls: list[str]) -> list[int]:
    return [int(m) for sql in sqls for m in re.findall(r"FIRSTROW = (\d+)", sql)]


class TestSnowflake:
    @pytest.mark.parametrize("parts", PARTS)
    @patch("benchbox.platforms.snowflake.snowflake")
    def test_stage_copies_each_header_group_with_its_own_file_format(self, _snowflake, tmp_path, parts):
        from benchbox.platforms.snowflake import SnowflakeAdapter

        files, source = native_table(tmp_path, parts)
        cursor = Mock()
        cursor.fetchall.return_value = []
        cursor.fetchone.return_value = (TOTAL_ROWS,)
        adapter = SnowflakeAdapter(
            account="a", username="u", password="p", compute_resource="WH", database="DB", schema="PUBLIC"
        )

        count = adapter._load_table_from_stage(cursor, "items", "ITEMS", files, source, NO_BENCHMARK)

        sqls = [str(call.args[0]) for call in cursor.execute.call_args_list]
        puts = [s for s in sqls if s.startswith("PUT ")]
        copies = [s for s in sqls if "COPY INTO" in s]
        formats = [s for s in sqls if "CREATE FILE FORMAT" in s]
        assert count == TOTAL_ROWS
        assert len(puts) == parts
        if parts == 1:
            assert len(copies) == 1
            assert "FROM @%ITEMS\n" in copies[0]
            assert "SKIP_HEADER = 1" in formats[0]
            assert " @%ITEMS/g" not in puts[0]
        else:
            assert len(copies) == 2
            assert "FROM @%ITEMS/g0/" in copies[0] and "FROM @%ITEMS/g1/" in copies[1]
            assert "SKIP_HEADER = 1" in formats[0]
            assert "BENCHBOX_TBL_FORMAT" in copies[1]
            assert puts[0].endswith("@%ITEMS/g0/ OVERWRITE = TRUE")
            assert all(p.endswith("@%ITEMS/g1/ OVERWRITE = TRUE") for p in puts[1:])

    @patch("benchbox.platforms.snowflake.snowflake")
    def test_header_free_parts_keep_a_non_default_delimiter(self, _snowflake, tmp_path):
        from benchbox.platforms.snowflake import SnowflakeAdapter

        files, source = native_table(tmp_path, 2)
        source.table_metadata["items"]["csv_delimiter"] = ";"
        cursor = Mock()
        cursor.fetchall.return_value = []
        cursor.fetchone.return_value = (TOTAL_ROWS,)
        adapter = SnowflakeAdapter(
            account="a", username="u", password="p", compute_resource="WH", database="DB", schema="PUBLIC"
        )

        adapter._load_table_from_stage(cursor, "items", "ITEMS", files, source, NO_BENCHMARK)

        sqls = [str(call.args[0]) for call in cursor.execute.call_args_list]
        formats = [s for s in sqls if "CREATE FILE FORMAT" in s]
        copies = [s for s in sqls if "COPY INTO" in s]
        assert len(formats) == 2
        assert all("FIELD_DELIMITER = ';'" in s for s in formats)
        assert "SKIP_HEADER = 1" in formats[0] and "SKIP_HEADER = 0" in formats[1]
        assert all("BENCHBOX_DYN_" in s for s in copies)


class TestBigQuery:
    @pytest.mark.parametrize("parts", PARTS)
    @patch("benchbox.platforms.bigquery.bigquery")
    def test_load_jobs_split_by_header_and_append_after_the_first(self, mock_bigquery, tmp_path, parts):
        from benchbox.platforms.bigquery import BigQueryAdapter

        mock_bigquery.WriteDisposition.WRITE_TRUNCATE = "WRITE_TRUNCATE"
        mock_bigquery.WriteDisposition.WRITE_APPEND = "WRITE_APPEND"
        mock_bigquery.SourceFormat.CSV = "CSV"

        def make_config(**kwargs):
            config = Mock()
            for key, value in kwargs.items():
                setattr(config, key, value)
            config.to_api_repr.side_effect = lambda: {
                "load": {
                    "sourceFormat": "CSV",
                    "fieldDelimiter": config.field_delimiter,
                    "skipLeadingRows": config.skip_leading_rows,
                }
            }
            return config

        mock_bigquery.LoadJobConfig.side_effect = make_config
        files, source = native_table(tmp_path, parts)
        adapter = BigQueryAdapter(project_id="p", dataset_id="d", storage_bucket="b", storage_prefix="x")
        bucket = Mock()
        connection = Mock()
        seen = []
        connection.load_table_from_uri.side_effect = lambda uris, ref, job_config: (
            seen.append((list(uris), job_config.skip_leading_rows, job_config.write_disposition)) or Mock()
        )

        with patch.object(adapter, "_get_table_row_count", return_value=TOTAL_ROWS):
            count = adapter._load_table_via_cloud_storage(connection, bucket, "items", files, source, NO_BENCHMARK)

        assert count == TOTAL_ROWS
        if parts == 1:
            assert [(skip, disposition) for _, skip, disposition in seen] == [(1, "WRITE_TRUNCATE")]
        else:
            assert [(len(uris), skip, disposition) for uris, skip, disposition in seen] == [
                (1, 1, "WRITE_TRUNCATE"),
                (parts - 1, 0, "WRITE_APPEND"),
            ]


class TestDatabricks:
    @pytest.mark.parametrize("parts", PARTS)
    def test_copy_into_uses_header_options_per_source_file(self, tmp_path, parts):
        from tests.unit.platforms.test_databricks_adapter_coverage import _make_adapter

        files, source = native_table(tmp_path, parts)
        adapter = _make_adapter()
        adapter.catalog = "main"
        adapter.schema = "bench"
        adapter.get_effective_tuning_configuration = Mock(return_value=None)
        adapter.enable_delta_optimization = False
        cursor = MagicMock()
        cursor.fetchone.return_value = (TOTAL_ROWS,)
        cursor.fetchall.return_value = [("id", "int", ""), ("name", "string", "")]

        with (
            patch("benchbox.platforms.databricks.adapter.mono_time", return_value=0.0),
            patch("benchbox.platforms.databricks.adapter.elapsed_seconds", return_value=0.0),
        ):
            adapter._load_single_table(
                cursor=cursor,
                connection=MagicMock(),
                benchmark=None,
                table_name="items",
                file_path=files if parts > 1 else files[0],
                stage_root="dbfs:/Volumes/main/bench",
                existing_tables={"items"},
                data_source=source,
            )

        copies = [str(c.args[0]) for c in cursor.execute.call_args_list if "COPY INTO" in str(c.args[0])]
        assert len(copies) == parts
        assert "'header'='true'" in copies[0] and "CAST(`id` AS int)" in copies[0]
        for statement in copies[1:]:
            assert "'header'='false'" in statement
            assert "CAST(" not in statement


def _redshift_adapter():
    from benchbox.platforms.redshift import RedshiftAdapter

    try:
        return RedshiftAdapter(
            host="h",
            database="d",
            username="u",
            password="p",
            schema="public",
            s3_bucket="b",
            s3_prefix="data",
            iam_role="arn:aws:iam::123456789012:role/r",
        )
    except ImportError:
        pytest.skip("Redshift drivers not installed")


class TestRedshift:
    @pytest.mark.parametrize("parts", PARTS)
    def test_copy_statements_ignore_the_header_only_for_header_files(self, tmp_path, parts):
        files, source = native_table(tmp_path, parts)
        adapter = _redshift_adapter()
        cursor = Mock()
        cursor.fetchone.return_value = (TOTAL_ROWS,)
        s3 = Mock()

        with patch.object(adapter, "_upload_file_to_s3", side_effect=lambda c, f, t, i: f"s3://b/data/{f.name}"):
            count = adapter._load_table_via_s3(cursor, s3, "items", files, Mock(), source, NO_BENCHMARK)

        copies = [str(c.args[0]) for c in cursor.execute.call_args_list if 'COPY "public".items' in str(c.args[0])]
        manifests = [c.kwargs["Key"] for c in s3.put_object.call_args_list]
        assert count == TOTAL_ROWS
        if parts == 1:
            assert len(copies) == 1 and "IGNOREHEADER 1" in copies[0]
            assert manifests == []
        else:
            assert len(copies) == 2
            assert "IGNOREHEADER 1" in copies[0] and "IGNOREHEADER 0" in copies[1]
            assert "s3://b/data/items.tbl.1" in copies[0]
            if parts > 2:
                assert len(set(manifests)) == 1
                assert "items_g1_manifest.json" in copies[1]
            assert len(manifests) == (1 if parts > 2 else 0)

    def test_legacy_table_without_header_keeps_ignoreheader_zero(self, tmp_path):
        path = tmp_path / "items.tbl"
        path.write_text("1|a\n")
        adapter = _redshift_adapter()
        cursor = Mock()
        cursor.fetchone.return_value = (1,)

        with patch.object(adapter, "_upload_file_to_s3", return_value="s3://b/data/items.tbl"):
            adapter._load_table_via_s3(cursor, Mock(), "items", [path], Mock())

        copy_sql = str(cursor.execute.call_args_list[0].args[0])
        assert "IGNOREHEADER 0" in copy_sql


def _synapse_adapter(monkeypatch):
    import benchbox.platforms.azure_synapse as module

    monkeypatch.setattr(module, "pyodbc", Mock())
    monkeypatch.setattr(module, "check_platform_dependencies", lambda *a, **k: (True, []))
    return module.AzureSynapseAdapter(server="s.sql.azuresynapse.net", username="u", password="p")


def _insert_row_literals(cursor: Mock) -> list[str]:
    literals: list[str] = []
    for call in cursor.execute.call_args_list:
        sql = str(call.args[0])
        if sql.startswith("INSERT INTO"):
            literals.extend(re.findall(r"\(('[^)]*')\)|\(('[^']*'(?:, '[^']*')*)\)", sql.split("VALUES", 1)[1]))
    return [a or b for a, b in literals]


class TestSynapse:
    @pytest.mark.parametrize("parts", PARTS)
    def test_blob_copy_uses_firstrow_two_only_for_header_files(self, tmp_path, monkeypatch, parts):
        files, source = native_table(tmp_path, parts)
        adapter = _synapse_adapter(monkeypatch)
        cursor = Mock()
        cursor.fetchone.return_value = (TOTAL_ROWS,)

        with (
            patch.object(adapter, "_setup_external_data_source"),
            patch.object(adapter, "_upload_to_blob", return_value=[f"https://x/{f.name}" for f in files]),
        ):
            stats = adapter._load_data_via_blob(cursor, source, tmp_path, NO_BENCHMARK)

        copies = [str(c.args[0]) for c in cursor.execute.call_args_list if "COPY INTO" in str(c.args[0])]
        assert stats == {"items": TOTAL_ROWS}
        assert _first_rows(copies) == expected_first_rows(parts)

    @pytest.mark.parametrize("parts", PARTS)
    def test_direct_insert_skips_the_header_line_only_in_header_files(self, tmp_path, monkeypatch, parts):
        files, source = native_table(tmp_path, parts)
        adapter = _synapse_adapter(monkeypatch)
        cursor = Mock()

        stats = adapter._load_data_direct(cursor, source, tmp_path, NO_BENCHMARK)

        inserted = [
            sql for sql in (str(c.args[0]) for c in cursor.execute.call_args_list) if sql.startswith("INSERT INTO")
        ]
        assert stats == {"items": TOTAL_ROWS}
        assert all("'id'" not in sql for sql in inserted)
        assert sum(sql.count("), (") + 1 for sql in inserted) == TOTAL_ROWS


@pytest.fixture()
def fabric_adapter(monkeypatch):
    import benchbox.platforms.fabric_warehouse as module

    mock_pyodbc = MagicMock()
    mock_pyodbc.Error = Exception
    monkeypatch.setattr(module, "pyodbc", mock_pyodbc)
    monkeypatch.setattr(module, "check_platform_dependencies", lambda *a, **k: (True, []))
    return module.FabricWarehouseAdapter(workspace="ws", database="wh", auth_method="default_credential")


class TestFabric:
    @pytest.mark.parametrize("parts", PARTS)
    def test_onelake_copy_uses_firstrow_two_only_for_header_files(self, tmp_path, fabric_adapter, parts):
        files, source = native_table(tmp_path, parts)
        cursor = Mock()
        counts = iter(range(1, 100))
        cursor.fetchone.side_effect = lambda: (next(counts),)
        connection = Mock()
        connection.cursor.return_value = cursor

        with patch.object(fabric_adapter, "_upload_to_onelake", side_effect=lambda f, t: f"abfss://x/{f.name}"):
            fabric_adapter._load_data_via_onelake(connection, "items", files, source, NO_BENCHMARK)

        copies = [str(c.args[0]) for c in cursor.execute.call_args_list if "COPY INTO" in str(c.args[0])]
        assert _first_rows(copies) == expected_first_rows(parts)

    @pytest.mark.parametrize("parts", PARTS)
    def test_direct_insert_skips_the_header_row_only_in_header_files(self, tmp_path, fabric_adapter, parts):
        files, source = native_table(tmp_path, parts)
        cursor = Mock()
        connection = Mock()
        connection.cursor.return_value = cursor
        batches: list[list[list[str]]] = []

        with patch.object(fabric_adapter, "_insert_batch", side_effect=lambda c, t, b: batches.append(b)):
            total = fabric_adapter._load_data_direct(connection, "items", files, source, NO_BENCHMARK)

        rows = [row for batch in batches for row in batch]
        assert total == TOTAL_ROWS == len(rows)
        assert ["id", "name"] not in rows


def _firebolt_adapter():
    from benchbox.platforms.firebolt import FireboltAdapter

    try:
        return FireboltAdapter()
    except ImportError:
        pytest.skip("Firebolt SDK not installed")


def _dialect_for(source: DataSource, path: Path):
    from benchbox.platforms.base.data_loading import resolve_csv_dialect

    return resolve_csv_dialect(source, "items", path, NO_BENCHMARK)


class TestFirebolt:
    @pytest.mark.parametrize("parts", PARTS)
    def test_insert_batching_skips_the_header_only_in_header_files(self, tmp_path, parts):
        files, source = native_table(tmp_path, parts)
        adapter = _firebolt_adapter()
        rows: list[tuple] = []

        with patch.object(adapter, "_execute_batch_insert", side_effect=lambda c, sql, batch: rows.extend(batch)):
            total = sum(
                adapter._load_file_via_insert(Mock(), "?", '"items"', path, _dialect_for(source, path))
                for path in files
            )

        assert total == TOTAL_ROWS == len(rows)
        assert ("id", "name") not in rows

    @pytest.mark.parametrize("parts", PARTS)
    def test_core_upload_sends_files_without_the_header_row(self, tmp_path, parts):
        files, source = native_table(tmp_path, parts)
        adapter = _firebolt_adapter()
        uploaded: list[str] = []
        counter = {"rows": 0}

        def post(sql, part_name, path):
            text = path.read_text(encoding="utf-8")
            uploaded.append(text)
            counter["rows"] += len([line for line in text.splitlines() if line])

        with (
            patch.object(adapter, "_core_table_column_types", return_value=["integer", "text"]),
            patch.object(adapter, "_count_rows", side_effect=lambda cursor, table: counter["rows"]),
            patch.object(adapter, "_post_core_upload", side_effect=post),
        ):
            total = sum(
                adapter._load_file_via_core_upload(Mock(), "items", '"items"', path, _dialect_for(source, path))
                for path in files
            )

        assert total == TOTAL_ROWS
        assert not any(text.startswith(HEADER) for text in uploaded)

    @pytest.mark.parametrize("parts", PARTS)
    def test_s3_staging_uploads_header_free_files(self, tmp_path, monkeypatch, parts):
        files, source = native_table(tmp_path, parts)
        adapter = _firebolt_adapter()
        adapter.s3_staging_url = "s3://bucket/prefix/"
        uploads: list[str] = []
        s3_client = Mock()
        s3_client.upload_file.side_effect = lambda path, bucket, key: uploads.append(
            Path(path).read_text(encoding="utf-8")
        )
        monkeypatch.setattr(adapter, "_create_s3_client", lambda: s3_client)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
        cursor = Mock()
        cursor.rowcount = 1
        cursor.fetchall.return_value = []
        connection = Mock()
        connection.cursor.return_value = cursor

        with patch.object(adapter, "_resolve_data_files", return_value=source):
            adapter._load_data_via_s3(NO_BENCHMARK, connection, tmp_path)

        assert len(uploads) == parts
        assert sum(len([line for line in text.splitlines() if line]) for text in uploads) == TOTAL_ROWS
        assert not any(text.startswith(HEADER) for text in uploads)


class SimulatedHiveCursor:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self._result: list[tuple] = []
        self._tables: dict[str, int] = {}

    def execute(self, sql: str) -> None:
        self.statements.append(sql)
        self._result = []
        create = re.match(r"CREATE TABLE (\S+) \(.*external_location = 'file://([^']+)'", sql)
        if create:
            skip = 1 if "skip_header_line_count = 1" in sql else 0
            total = 0
            for staged in Path(create.group(2)).iterdir():
                total += max(len([line for line in staged.read_text(encoding="utf-8").splitlines() if line]) - skip, 0)
            self._tables[create.group(1)] = total
        count = re.match(r"SELECT count\(\*\) FROM (\S+)", sql)
        if count:
            self._result = [(self._tables[count.group(1)],)]
        insert = re.match(r"INSERT INTO \S+ SELECT .* FROM (\S+)$", sql)
        if insert:
            self._result = [(self._tables[insert.group(1)],)]

    def fetchall(self) -> list[tuple]:
        return self._result


class TestPrestoTrinoBulk:
    @pytest.mark.parametrize("parts", PARTS)
    def test_each_header_group_gets_its_own_external_table_and_insert(self, tmp_path, parts):
        from benchbox.platforms.base.data_loading import resolve_csv_dialect
        from benchbox.platforms.presto_trino_bulk import BulkLoadSettings, bulk_load_table

        files, source = native_table(tmp_path, parts)
        cursor = SimulatedHiveCursor()
        settings = BulkLoadSettings("hive", frozenset(), "null_format")

        inserted = bulk_load_table(
            cursor,
            settings=settings,
            target_table="memory.default.items",
            ext_name="default_items",
            columns=[("id", "integer"), ("name", "varchar")],
            files=files,
            dialect=resolve_csv_dialect(source, "items", files[0], NO_BENCHMARK),
            logger=logging.getLogger("test"),
            file_headers=source.table_metadata["items"].get("csv_file_headers"),
        )

        creates = [s for s in cursor.statements if s.startswith("CREATE TABLE")]
        inserts = [s for s in cursor.statements if s.startswith("INSERT INTO")]
        drops = [s for s in cursor.statements if s.startswith("DROP TABLE")]
        assert inserted == TOTAL_ROWS
        if parts == 1:
            assert len(creates) == len(inserts) == 1
            assert "skip_header_line_count = 1" in creates[0]
            assert "default_items " in creates[0]
        else:
            assert len(creates) == len(inserts) == 2
            assert "hive.benchbox_stage.default_items_g0" in creates[0]
            assert "hive.benchbox_stage.default_items_g1" in creates[1]
            assert "skip_header_line_count = 1" in creates[0]
            assert "skip_header_line_count" not in creates[1]
            assert inserts[0].endswith("FROM hive.benchbox_stage.default_items_g0")
            assert inserts[1].endswith("FROM hive.benchbox_stage.default_items_g1")
        assert len(drops) >= len(creates)


class TestDataFusion:
    @pytest.mark.parametrize("parts", [2, 4])
    def test_external_table_union_sets_has_header_per_shard(self, tmp_path, parts):
        from benchbox.platforms.datafusion import DataFusionAdapter

        files, source = native_table(tmp_path, parts)
        try:
            adapter = DataFusionAdapter()
        except ImportError:
            pytest.skip("DataFusion not installed")
        adapter._table_schemas = {
            "items": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "name", "type": "VARCHAR"}]}
        }
        connection = MagicMock()
        connection.sql.return_value.collect.return_value = [MagicMock(**{"column.return_value": [TOTAL_ROWS]})]

        adapter._load_table_csv(connection, "items", files, tmp_path, "tbl", source, NO_BENCHMARK)

        shard_sql = [str(c.args[0]) for c in connection.sql.call_args_list if "CREATE EXTERNAL TABLE" in str(c.args[0])]
        flags = [re.search(r"'has_header' '(\w+)'", sql).group(1) for sql in shard_sql]
        assert flags == ["true"] + ["false"] * (parts - 1)
