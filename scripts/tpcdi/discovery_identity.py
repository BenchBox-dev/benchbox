from __future__ import annotations

import tempfile

import chdb

from benchbox.platforms.clickhouse.adapter import ClickHouseAdapter
from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

print("IDENTITY chdb", chdb.__version__)
for adapter_class in (ClickHouseAdapter, ClickHouseLocalAdapter):
    adapter = adapter_class(database_path=tempfile.mkdtemp() + "/db")
    connection = adapter.create_connection()
    print(
        "IDENTITY",
        adapter_class.__name__,
        adapter.platform_name,
        adapter.deployment_mode,
        type(connection).__module__,
        type(connection).__name__,
        connection.execute("SELECT version()"),
    )
    connection.close()
