from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from typing import Any, NamedTuple

import pytest

from benchbox.core.benchmark_registry import get_benchmark_class
from benchbox.platforms.base.result_capture import materialized_result_validation
from benchbox.platforms.datafusion import DataFusionAdapter

pytest.importorskip("datafusion")

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcds]


class Sale(NamedTuple):
    item: int
    order: int
    quantity: int
    returned: int
    paid_cents: int
    refund_cents: int


def _evenly_priced(item: int, order: int, returned: int, price_cents: int) -> Sale:
    return Sale(item, order, 100, returned, 100 * price_cents, returned * price_cents)


_LEADERS = [Sale(item, item, 100, 50, 4_000_000, 2_000_000) for item in range(1, 10)]
_MOST_UNITS = 10**11 - 1
_MOST_CENTS = 10**13 - 1

_CASES = {
    "summed sales": [
        *(_evenly_priced(item, 2 * item + line, 89, 12_000) for item in range(1, 10) for line in range(2)),
        _evenly_priced(10, 20, 90, 12_000),
        _evenly_priced(10, 21, 91, 12_001),
        _evenly_priced(11, 22, 90, 12_001),
        _evenly_priced(11, 23, 91, 12_002),
        _evenly_priced(12, 24, 87, 12_000),
        _evenly_priced(12, 25, 93, 18_000),
    ],
    "adjacent currency ratios": [
        *_LEADERS,
        Sale(10, 10, 100, 90, _MOST_CENTS, _MOST_CENTS - 1),
        Sale(11, 11, 100, 90, _MOST_CENTS - 1, _MOST_CENTS - 2),
        Sale(12, 12, 100, 60, 1_500_000, 1_500_000),
    ],
    "adjacent quantity ratios": [
        *_LEADERS,
        Sale(10, 10, _MOST_UNITS, _MOST_UNITS - 1, 2_000_000, 1_800_000),
        Sale(11, 11, _MOST_UNITS - 1, _MOST_UNITS - 2, 2_000_000, 1_800_000),
        Sale(12, 12, 100, 100, 4_000_000, 2_400_000),
    ],
}


def _exact_ranks(sales: list[Sale]) -> list[tuple[int, int, int]]:
    by_item: dict[int, list[Sale]] = defaultdict(list)
    for sale in sales:
        by_item[sale.item].append(sale)
    ratios = {
        item: (
            Fraction(sum(line.returned for line in lines), sum(line.quantity for line in lines)),
            Fraction(sum(line.refund_cents for line in lines), sum(line.paid_cents for line in lines)),
        )
        for item, lines in by_item.items()
    }
    ranked = [
        (
            1 + sum(other[0] < quantity for other in ratios.values()),
            1 + sum(other[1] < currency for other in ratios.values()),
            item,
        )
        for item, (quantity, currency) in ratios.items()
    ]
    return [(item, quantity, currency) for quantity, currency, item in sorted(ranked) if min(quantity, currency) <= 10]


def _create_tables(connection: Any, family: str, sales: list[Sale]) -> None:
    values = ",".join(str(tuple(sale)) for sale in sales)
    connection.sql(
        "CREATE VIEW facts AS SELECT item, ord, qty, ret, CAST(paid * 0.01 AS DECIMAL(15,2)) AS paid, "
        f"CAST(amt * 0.01 AS DECIMAL(15,2)) AS amt FROM (VALUES {values}) t(item, ord, qty, ret, paid, amt)"
    ).collect()
    if family == "tpcds_obt":
        connection.sql(
            "CREATE VIEW tpcds_sales_returns_obt AS SELECT channel, item + offset_id AS item_sk, qty AS quantity, "
            "ret AS return_quantity, paid AS net_paid, amt AS return_amount, 10 AS net_profit, "
            "2000 AS sold_date_d_year, 12 AS sold_date_d_moy FROM facts CROSS JOIN "
            "(VALUES ('web', 0), ('catalog', 100), ('store', 200)) AS channels(channel, offset_id)"
        ).collect()
        return
    connection.sql("CREATE VIEW date_dim AS SELECT 2451885 AS d_date_sk, 2000 AS d_year, 12 AS d_moy").collect()
    for channel, prefix, key, refund, offset in (
        ("web", "w", "order_number", "return_amt", 0),
        ("catalog", "c", "order_number", "return_amount", 100),
        ("store", "s", "ticket_number", "return_amt", 200),
    ):
        connection.sql(
            f"CREATE VIEW {channel}_sales AS SELECT item + {offset} AS {prefix}s_item_sk, ord AS {prefix}s_{key}, "
            f"qty AS {prefix}s_quantity, paid AS {prefix}s_net_paid, 10 AS {prefix}s_net_profit, "
            f"2451885 AS {prefix}s_sold_date_sk FROM facts"
        ).collect()
        connection.sql(
            f"CREATE VIEW {channel}_returns AS SELECT item + {offset} AS {prefix}r_item_sk, ord AS {prefix}r_{key}, "
            f"ret AS {prefix}r_return_quantity, amt AS {prefix}r_{refund} FROM facts"
        ).collect()


def _run_q49(tmp_path: Any, family: str, sales: list[Sale]) -> tuple[dict[str, Any], list[tuple[Any, ...]]]:
    adapter = DataFusionAdapter(
        data_format="parquet", memory_limit="256MB", working_dir=str(tmp_path / "work"), batch_size=1024
    )
    connection = adapter.create_connection()
    _create_tables(connection, family, sales)
    sql = adapter._get_dialect_queries(get_benchmark_class(family)(scale_factor=1), family, None)["49"]
    rows: list[tuple[Any, ...]] = []
    with materialized_result_validation(lambda _, result: rows.extend(result)):
        result = adapter.execute_query(connection, sql, "49", benchmark_type=family, validate_row_count=False)
    return result, rows


@pytest.mark.parametrize("family", ["tpcds", "tpcds_obt"])
@pytest.mark.parametrize("case", _CASES)
def test_q49_ranks_match_exact_fractions(tmp_path, family, case):
    result, rows = _run_q49(tmp_path, family, _CASES[case])

    assert result["status"] == "SUCCESS", result
    ranks = _exact_ranks(_CASES[case])
    assert [(channel, item, quantity, currency) for channel, item, _, quantity, currency in rows] == [
        (channel, item + offset, quantity, currency)
        for channel, offset in (("catalog", 100), ("store", 200), ("web", 0))
        for item, quantity, currency in ranks
    ]


@pytest.mark.parametrize("family", ["tpcds", "tpcds_obt"])
def test_q49_still_reports_an_amount_too_large_for_the_published_cast(tmp_path, family):
    result, _ = _run_q49(tmp_path, family, [*_LEADERS, Sale(10, 10, 100, 90, _MOST_CENTS, _MOST_CENTS + 1)])

    assert result["status"] != "SUCCESS"
    assert "decimal" in str(result).lower()
