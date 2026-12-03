from __future__ import annotations

import pytest

from tests.unit.core.tpcdi.test_etl_historical import warehouse

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

duckdb = pytest.importorskip("duckdb")


def test_steps_report_the_rows_they_insert(warehouse):
    _, results = warehouse
    assert {result.step.table: result.rows for result in results} == {
        "DimCompany": 3,
        "DimSecurity": 3,
        "Financial": 2,
        "DimCustomer": 4,
        "DimAccount": 7,
        "Prospect": 3,
    }
