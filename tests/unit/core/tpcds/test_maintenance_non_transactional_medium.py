from __future__ import annotations

import pytest

from benchbox.core.tpcds.maintenance_functions import (
    MAINTENANCE_FUNCTIONS_BY_NAME,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcds]

RETURNS_DELETES = ("DF_CS", "DF_SS", "DF_WS")


def test_other_dialects_keep_the_exists_form() -> None:
    for name in RETURNS_DELETES:
        function = MAINTENANCE_FUNCTIONS_BY_NAME[name]
        assert "EXISTS" in function.statements_for("mysql")[0].upper()
        for dialect in (None, "duckdb", "postgres"):
            assert function.statements_for(dialect) == function.statements
            assert "EXISTS" in function.statements_for(dialect)[0].upper()
