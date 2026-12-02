import sys
from pathlib import Path
from unittest.mock import patch

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


project_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(project_root))

from tests.utilities.optional_engines import require_chdb

require_chdb()

from benchbox.platforms.clickhouse import ClickHouseAdapter


class TestClickHouseEmbeddedIntegration:
    def test_basic_table_operations(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=None):

            class _FakeClient:
                def __init__(self, db_path=None):
                    self.tables = set()

                def execute(self, q, params=None):
                    uq = q.strip().upper()
                    if uq.startswith("CREATE TABLE"):
                        self.tables.add("TEST_TABLE")
                        return []
                    if uq.startswith("INSERT"):
                        return []
                    if uq.startswith("SELECT"):
                        return [(1, "Alice"), (2, "Bob")]
                    if uq.startswith("DROP TABLE"):
                        self.tables.discard("TEST_TABLE")
                        return []
                    return []

                def close(self):
                    pass

            with patch("benchbox.platforms.clickhouse.setup.ClickHouseLocalClient", _FakeClient):
                connection = adapter.create_connection()

        create_result = adapter.execute_query(
            connection,
            "CREATE TABLE IF NOT EXISTS test_table (id Int32, name String) ENGINE = Memory",
            "create_test",
        )
        assert create_result["status"] == "SUCCESS"

        insert_result = adapter.execute_query(
            connection,
            "INSERT INTO test_table VALUES (1, 'Alice'), (2, 'Bob')",
            "insert_test",
        )
        assert insert_result["status"] == "SUCCESS"

        select_result = adapter.execute_query(connection, "SELECT * FROM test_table ORDER BY id", "select_test")
        assert select_result["status"] == "SUCCESS"
        assert select_result["rows_returned"] == 2

        drop_result = adapter.execute_query(connection, "DROP TABLE IF EXISTS test_table", "drop_test")
        assert drop_result["status"] == "SUCCESS"
