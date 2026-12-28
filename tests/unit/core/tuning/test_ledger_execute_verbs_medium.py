from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from benchbox.core.tuning.applied_ledger import (
    PHASE_DDL,
)
from tests.unit.core.tuning.test_ledger_execute_verbs import _ddl_proxy, _SqlDriver

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestAdapterCreateSchema:
    def test_spark_tuned_schema_ddl_reaches_the_ledger(self) -> None:
        from benchbox.platforms.spark import SparkAdapter

        driver = _SqlDriver()
        proxy, ledger = _ddl_proxy(driver, SparkAdapter.ledger_execute_verbs)
        fake_self = SimpleNamespace(
            _create_schema_with_tuning=lambda *a, **k: (
                "CREATE TABLE orders (o_id INT, o_date DATE) USING parquet PARTITIONED BY (o_date);\n"
                "CREATE TABLE lineitem (l_id INT, l_key INT) USING delta CLUSTER BY (l_key);\n"
                "CREATE TABLE plain (p_id INT);"
            ),
            table_format="parquet",
            logger=logging.getLogger("test"),
            _remove_orphaned_table_location=lambda *a, **k: None,
            claim_database_for_schema=lambda *a, **k: None,
            _staging_ownership_claim=lambda *a, **k: None,
            _record_primitive_ddl=lambda *a, **k: None,
            _marker_is_pending=lambda _: False,
            require_ownership_to_drop=lambda *a, **k: None,
        )

        SparkAdapter.create_schema(fake_self, SimpleNamespace(), proxy)

        assert len(driver.calls) == 3
        recorded = [s.statement for s in ledger.statements]
        assert len(recorded) == 2
        assert any("PARTITIONED BY" in s for s in recorded)
        assert any("CLUSTER BY" in s for s in recorded)
        assert {s.phase for s in ledger.statements} == {PHASE_DDL}
        assert ledger.overall_status(tuning_enabled=True, has_config=True) == "applied_unverified"
