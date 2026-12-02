from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.tuning.interface import (
    TableTuning,
    TuningColumn,
)
from benchbox.core.tuning.metadata import TuningMetadataManager
from tests.unit.core.tuning.test_platform_identity_keys import _MetadataStubAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestMetadataPersistsCanonicalKey:
    def _saved_platforms(self, manager: TuningMetadataManager) -> set[str]:
        from benchbox.core.tuning.interface import BenchmarkTunings

        tunings = BenchmarkTunings("tpch")
        tunings.add_table_tuning(
            TableTuning(
                table_name="orders",
                sorting=[TuningColumn(name="o_orderkey", type="INTEGER", order=1)],
            )
        )

        captured: dict[str, Any] = {"records": None}
        manager.create_metadata_table = lambda: True
        manager.clear_tunings = lambda _bn=None: True
        manager._batch_insert_records = lambda records: captured.__setitem__("records", records)

        assert manager.save_tunings(tunings) is True
        assert captured["records"]
        return {record.platform for record in captured["records"]}

    def test_create_table_sql_dispatches_on_canonical_key(self):
        adapter = _MetadataStubAdapter("ClickHouse (Local)", canonical_platform_type="clickhouse-local")
        manager = TuningMetadataManager(adapter)
        assert "ENGINE=MergeTree()" in manager._get_create_table_sql()
        assert manager._get_create_index_sql() is None
