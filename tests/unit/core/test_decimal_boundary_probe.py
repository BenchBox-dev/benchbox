from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

import duckdb
import pytest
from duckdb.func import SPECIAL

from tests.integration.platforms.decimal_boundary_probe import Execute, render_queries, run_cases

pytestmark = [pytest.mark.unit, pytest.mark.medium]

QUERIES = (75, 49)


@pytest.fixture(scope="module")
def rendered() -> dict[tuple[str, int], str]:
    return render_queries("duckdb", QUERIES)


def _control(rendered: dict[tuple[str, int], str], scale: int) -> list[dict[str, Any]]:
    def exact_ratio(numerator: Decimal | None, denominator: Decimal | None) -> Any:
        if numerator is None or not denominator:
            return None
        with localcontext() as context:
            context.prec = 60
            return (numerator / denominator).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)

    connection = duckdb.connect()
    connection.create_function(
        "exact_ratio",
        exact_ratio,
        [duckdb.decimal_type(38, 6), duckdb.decimal_type(38, 6)],
        duckdb.decimal_type(38, scale),
        null_handling=SPECIAL,
    )
    connection.execute('CREATE MACRO "/"(numerator, denominator) AS exact_ratio(numerator, denominator)')

    def execute(sql: str) -> Sequence[tuple[Any, ...]]:
        return connection.execute(sql).fetchall()

    run: Execute = execute
    try:
        return list(run_cases(run, "duckdb", rendered, QUERIES))
    finally:
        connection.close()


def test_exact_division_control_reaches_every_expected_outcome(rendered) -> None:
    results = _control(rendered, scale=30)

    assert [r for r in results if r["status"] != "match"] == []
    assert max(r["max_return_ratio_error"] for r in results if r["query"] == "Q49") < 1e-29
    assert {r["layout"] for r in results} == {"standard", "obt"}
    for result in results:
        if result["case"] == "quantity-91-183-vs-92-185":
            cutoff = [(channel, item, rank) for channel, item, rank, _ in result["actual"] if rank == 10]
            assert cutoff == [("catalog", 10, 10), ("store", 10, 10), ("web", 10, 10)]
            assert not any(item == 11 for _, item, _, _ in result["actual"])
        if result["case"] == "currency-adjacent-extreme":
            assert {item for _, item, _, rank in result["actual"] if rank == 10} == {11}
            assert not any(item == 10 for _, item, _, _ in result["actual"])
        if result["case"] == "ratio-897-of-1000":
            assert result["actual"][0][6:9] == (1000, 897, -103)
        if result["case"] == "ratio-900-of-1000":
            assert result["actual"] == []


def test_four_decimal_division_is_detected_at_the_rank_cutoff(rendered) -> None:
    statuses = {(r["layout"], r["case"]): r["status"] for r in _control(rendered, scale=4)}

    for layout in ("standard", "obt"):
        for case in ("quantity-91-183-vs-92-185", "currency-91-183-vs-92-185", "currency-adjacent-extreme"):
            assert statuses[layout, case] == "deviation"
        for case in ("quantity-true-tie", "currency-true-tie"):
            assert statuses[layout, case] == "match"
