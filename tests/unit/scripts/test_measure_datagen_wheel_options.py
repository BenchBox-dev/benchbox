from __future__ import annotations

import pytest

from _project.scripts import measure_datagen_wheel_options as options

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("cell", "budget"),
    [
        ((1.0, "tbl"), (10.0, 512)),
        ((1.0, "parquet"), (8.0, 512)),
        ((10.0, "tbl"), (95.0, 1024)),
        ((10.0, "parquet"), (80.0, 1024)),
    ],
)
def test_vector_search_on_linux_uses_the_hosted_linux_budgets(cell, budget):
    assert options.budget_table("vector_search", "linux")[cell] == budget


def test_vector_search_elsewhere_keeps_the_synthetic_budgets():
    assert options.budget_table("vector_search", "darwin") is options.SYNTHETIC_BUDGETS


@pytest.mark.parametrize(
    ("group", "table"),
    [("tpch_skew", "SKEW_BUDGETS"), ("flightdata", "FLIGHTDATA_BUDGETS"), ("tsbs_devops", "SYNTHETIC_BUDGETS")],
)
def test_other_groups_keep_their_budgets_on_linux(group, table):
    assert options.budget_table(group, "linux") is getattr(options, table)
