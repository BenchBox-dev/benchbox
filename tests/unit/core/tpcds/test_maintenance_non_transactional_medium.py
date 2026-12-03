from __future__ import annotations

import pytest

from benchbox.core.tpcds.maintenance_functions import (
    MAINTENANCE_FUNCTIONS_BY_NAME,
)
from tests.unit.core.tpcds.test_maintenance_non_transactional import RETURNS_DELETES

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcds]


def test_other_dialects_keep_the_exists_form() -> None:
    for name in RETURNS_DELETES:
        function = MAINTENANCE_FUNCTIONS_BY_NAME[name]
        assert "EXISTS" in function.statements_for("mysql")[0].upper()
        for dialect in (None, "duckdb", "postgres"):
            assert function.statements_for(dialect) == function.statements
            assert "EXISTS" in function.statements_for(dialect)[0].upper()
