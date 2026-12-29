from __future__ import annotations

import pytest

from benchbox.core.tuning.applied_ledger import (
    PHASE_DDL,
)
from tests.unit.core.tuning.test_ledger_execute_verbs import _record_spark_schema, _SqlDriver

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestAdapterCreateSchema:
    def test_spark_tuned_schema_ddl_reaches_the_ledger(self) -> None:
        driver = _SqlDriver()
        ledger = _record_spark_schema(driver)

        assert len(driver.calls) == 3
        recorded = [s.statement for s in ledger.statements]
        assert len(recorded) == 2
        assert any("PARTITIONED BY" in s for s in recorded)
        assert any("CLUSTER BY" in s for s in recorded)
        assert {s.phase for s in ledger.statements} == {PHASE_DDL}
        assert ledger.overall_status(tuning_enabled=True, has_config=True) == "applied_unverified"
