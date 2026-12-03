from unittest.mock import MagicMock, patch

import pytest

from benchbox.utils.dialect_utils import translate_ddl

translate_ddl("CREATE TABLE t (a INT)", "athena")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestAthenaExternalTableDdlStagingPath:
    def test_staging_true_generates_textfile_format(self):
        with (
            patch.dict(
                "sys.modules",
                {
                    "boto3": MagicMock(),
                    "pyathena": MagicMock(),
                    "pyathena.cursor": MagicMock(),
                },
            ),
            patch("benchbox.platforms.athena.AthenaAdapter._validate_configuration"),
        ):
            from benchbox.platforms.athena import AthenaAdapter

            adapter = AthenaAdapter(
                s3_bucket="test-bucket",
                s3_prefix="data",
                database="benchbox_db",
                default_format="PARQUET",
            )
            sql = "CREATE TABLE orders (id INT, amount DECIMAL)"
            converted = adapter._external_table_ddl(sql, is_staging=True)[0]

            assert "EXTERNAL TABLE" in converted.upper()
            assert "TEXTFILE" in converted.upper() or "DELIMITED" in converted.upper()
