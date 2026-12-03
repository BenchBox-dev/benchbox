from __future__ import annotations

import pytest

from benchbox.core.tuning.metadata import TuningMetadataManager
from tests.unit.core.tuning.test_platform_identity_keys import _MetadataStubAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestMetadataPersistsCanonicalKey:
    def test_create_table_sql_dispatches_on_canonical_key(self):
        adapter = _MetadataStubAdapter("ClickHouse (Local)", canonical_platform_type="clickhouse-local")
        manager = TuningMetadataManager(adapter)
        assert "ENGINE=MergeTree()" in manager._get_create_table_sql()
        assert manager._get_create_index_sql() is None
