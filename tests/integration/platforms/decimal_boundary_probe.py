from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any
from uuid import uuid4

from benchbox.core.tpcds.benchmark import TPCDSBenchmark
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.platforms.starrocks.workload import _alias_derived_tables

Row = tuple[Any, ...]
Execute = Callable[[str], Sequence[Row]]

SEED = 1
LAYOUTS = ("standard", "obt")
ENGINE_QUERIES = {"presto": (75, 49), "trino": (75, 49), "doris": (49,), "starrocks": (49,)}
CHANNELS = {"web": ("web", "ws", "wr"), "catalog": ("catalog", "cs", "cr"), "store": ("store", "ss", "sr")}


@dataclass(frozen=True)
class Detail:
    channel: str
    year: int
    order: int
    item: int
    quantity: int | None
    net_paid: Decimal = Decimal("1.00")
    ext_price: Decimal = Decimal("1.00")
    return_quantity: int | None = None
    return_amount: Decimal | None = None


@dataclass(frozen=True)
class Case:
    query: int
    label: str
    details: tuple[Detail, ...]


@dataclass(frozen=True)
class Parameters:
    year: int
    category: str


def _money(value: str | int) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"))


def _q75_details(year: int, previous: int | None, current: int) -> tuple[Detail, ...]:
    details = []
    channels = tuple(CHANNELS)
    for sale_year, total in ((year - 1, previous), (year, current)):
        for position in range(10):
            quantity = None if total is None else total // 10 + int(position < total % 10)
            details.append(
                Detail(
                    channels[position % len(channels)],
                    sale_year,
                    order=len(details) + 1,
                    item=1,
                    quantity=quantity,
                    ext_price=_money(10 + position),
                )
            )
    return tuple(details)


def q75_cases(year: int) -> list[Case]:
    cases = [Case(75, f"ratio-{total}-of-1000", _q75_details(year, 1000, total)) for total in (894, 897, 899, 900, 901)]
    cases.append(Case(75, "zero-denominator", _q75_details(year, 0, 900)))
    cases.append(Case(75, "null-denominator", _q75_details(year, None, 900)))
    return cases


Pair = tuple[str | int, str | int]


def _q49_details(year: int, quantity_pairs: Sequence[Pair], amount_pairs: Sequence[Pair]) -> tuple[Detail, ...]:
    return tuple(
        Detail(
            channel,
            year,
            order=item,
            item=item,
            quantity=int(sold),
            net_paid=_money(paid),
            return_quantity=int(returned),
            return_amount=_money(amount),
        )
        for channel in CHANNELS
        for item, ((returned, sold), (amount, paid)) in enumerate(
            zip(quantity_pairs, amount_pairs, strict=True), start=1
        )
    )


def q49_cases(year: int) -> list[Case]:
    cases = []
    small_quantities: list[Pair] = [(item, 100) for item in range(1, 10)]
    other_amounts: list[Pair] = [(20000, 90000 - 1000 * item) for item in range(1, 10)]
    other_amounts += [(40000, 50000), (36000, 40000), (10001, 90000)]
    for label, tenth, eleventh in (
        ("quantity-91-183-vs-92-185", (91, 183), (92, 185)),
        ("quantity-true-tie", (91, 182), (92, 184)),
    ):
        pairs = [*small_quantities, tenth, eleventh, (9, 10)]
        cases.append(Case(49, label, _q49_details(year, pairs, other_amounts)))

    small_amounts: list[Pair] = [(20000 + 1000 * item, 90000) for item in range(1, 10)]
    other_quantities: list[Pair] = [*small_quantities, (8, 10), (9, 10), (1, 99)]
    for label, tenth, eleventh in (
        ("currency-91-183-vs-92-185", (45500, 91500), (46000, 92500)),
        ("currency-true-tie", (45500, 91000), (46000, 92000)),
        (
            "currency-adjacent-extreme",
            ("99999999999.98", "99999999999.99"),
            ("99999999999.97", "99999999999.98"),
        ),
    ):
        pairs = [*small_amounts, tenth, eleventh, (30000, 20000)]
        cases.append(Case(49, label, _q49_details(year, other_quantities, pairs)))
    return cases


def _total(values: Iterable[Any]) -> Any:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _expected_q75(case: Case, parameters: Parameters) -> list[Row]:
    distinct = {
        (
            d.year,
            None if d.quantity is None else d.quantity - (d.return_quantity or 0),
            d.ext_price - (d.return_amount or 0),
        )
        for d in case.details
    }
    totals = {
        year: (
            _total(count for sale_year, count, _ in distinct if sale_year == year),
            _total(amount for sale_year, _, amount in distinct if sale_year == year),
        )
        for year in (parameters.year - 1, parameters.year)
    }
    previous_count, previous_amount = totals[parameters.year - 1]
    current_count, current_amount = totals[parameters.year]
    if not previous_count or current_count is None or Fraction(current_count, previous_count) >= Fraction(9, 10):
        return []
    return [
        (
            parameters.year - 1,
            parameters.year,
            1,
            2,
            3,
            4,
            previous_count,
            current_count,
            current_count - previous_count,
            current_amount - previous_amount,
        )
    ]


def _rank(ratios: dict[int, Fraction], item: int) -> int:
    return 1 + sum(other < ratios[item] for other in ratios.values())


def _expected_q49(case: Case) -> list[Row]:
    rows = []
    for channel in CHANNELS:
        sales = [d for d in case.details if d.channel == channel]
        quantity = {d.item: Fraction(str(d.return_quantity)) / Fraction(str(d.quantity)) for d in sales}
        currency = {d.item: Fraction(str(d.return_amount)) / Fraction(d.net_paid) for d in sales}
        for item in quantity:
            return_rank, currency_rank = _rank(quantity, item), _rank(currency, item)
            if return_rank <= 10 or currency_rank <= 10:
                rows.append((channel, item, quantity[item], return_rank, currency_rank))
    return sorted(rows, key=lambda row: (row[0], row[3], row[4], row[1]))[:100]


def expected_rows(case: Case, parameters: Parameters) -> list[Row]:
    return _expected_q75(case, parameters) if case.query == 75 else _expected_q49(case)


def render_queries(dialect: str, queries: Sequence[int]) -> dict[tuple[str, int], str]:
    standard = TPCDSBenchmark(scale_factor=1.0, verbose=False)
    obt = TPCDSOBTBenchmark(scale_factor=1.0)
    rendered = {}
    for query in queries:
        rendered["standard", query] = standard.get_query(query, seed=SEED, scale_factor=1.0, dialect=dialect)
        rendered["obt", query] = obt.get_query(query, seed=SEED, dialect=dialect)
    for key, sql in rendered.items():
        sql = sql.rstrip().rstrip(";").rstrip()
        rendered[key] = _alias_derived_tables(sql) if dialect == "starrocks" else sql
    return rendered


def drawn_parameters(rendered: dict[tuple[str, int], str]) -> Parameters:
    text = "\n".join(rendered.values())
    years = set(re.findall(r"""d_year[`"]?\s*=\s*(\d{4})""", text))
    categories = set(re.findall(r"""i_category[`"]?\)?\s*=\s*'([^']+)'""", text))
    expected_categories = 1 if any(query == 75 for _, query in rendered) else 0
    if len(years) != 1 or len(categories) != expected_categories:
        raise RuntimeError(f"rendered parameters are not unique: years={years} categories={categories}")
    return Parameters(int(years.pop()), next(iter(categories), ""))


def _standard_tables() -> dict[str, list[tuple[str, str]]]:
    tables = {
        "date_dim": [("d_date_sk", "INT"), ("d_year", "INT"), ("d_moy", "INT")],
        "item": [
            ("i_item_sk", "INT"),
            ("i_brand_id", "INT"),
            ("i_class_id", "INT"),
            ("i_category_id", "INT"),
            ("i_manufact_id", "INT"),
            ("i_category", "VARCHAR(50)"),
        ],
    }
    for sales, prefix, returns in CHANNELS.values():
        order = "ticket_number" if prefix == "ss" else "order_number"
        amount = "return_amount" if returns == "cr" else "return_amt"
        tables[f"{sales}_sales"] = [
            (f"{prefix}_item_sk", "INT"),
            (f"{prefix}_{order}", "INT"),
            (f"{prefix}_sold_date_sk", "INT"),
            (f"{prefix}_quantity", "INT"),
            (f"{prefix}_net_paid", "money"),
            (f"{prefix}_net_profit", "money"),
            (f"{prefix}_ext_sales_price", "money"),
        ]
        tables[f"{sales}_returns"] = [
            (f"{returns}_item_sk", "INT"),
            (f"{returns}_{order}", "INT"),
            (f"{returns}_return_quantity", "INT"),
            (f"{returns}_{amount}", "money"),
        ]
    return tables


OBT_TABLE = "tpcds_sales_returns_obt"
OBT_COLUMNS = [
    ("item_sk", "INT"),
    ("channel", "VARCHAR(10)"),
    ("sold_date_sk", "INT"),
    ("sold_date_d_date_sk", "INT"),
    ("sold_date_d_year", "INT"),
    ("sold_date_d_moy", "INT"),
    ("item_i_item_sk", "INT"),
    ("item_i_brand_id", "INT"),
    ("item_i_class_id", "INT"),
    ("item_i_category_id", "INT"),
    ("item_i_manufact_id", "INT"),
    ("item_i_category", "VARCHAR(50)"),
    ("quantity", "INT"),
    ("net_paid", "money"),
    ("net_profit", "money"),
    ("ext_sales_price", "money"),
    ("return_quantity", "INT"),
    ("return_amount", "money"),
]


def fixture_tables(layout: str) -> dict[str, list[tuple[str, str]]]:
    return _standard_tables() if layout == "standard" else {OBT_TABLE: OBT_COLUMNS}


def _sales_lines(details: tuple[Detail, ...]) -> Iterator[Detail]:
    for sale in details:
        if sale.quantity is None or sale.quantity <= 100:
            yield sale
            continue
        assert sale.return_quantity is not None and sale.return_amount is not None
        for index in range(2):
            yield replace(
                sale,
                order=sale.order + index * len(details),
                quantity=(sale.quantity + index) // 2,
                return_quantity=(sale.return_quantity + index) // 2,
                net_paid=sale.net_paid / 2,
                return_amount=sale.return_amount / 2,
            )


def fixture_rows(layout: str, case: Case, parameters: Parameters) -> dict[str, list[Row]]:
    rows: dict[str, list[Row]] = {name: [] for name in fixture_tables(layout)}
    dates = {parameters.year - 1: 1, parameters.year: 2}
    profit = Decimal("2.00")
    items = sorted({d.item for d in case.details})
    if layout == "standard":
        rows["date_dim"] = [(key, year, 12) for year, key in dates.items()]
        rows["item"] = [(item, 1, 2, 3, 4, parameters.category) for item in items]
    for d in _sales_lines(case.details):
        date = dates[d.year]
        if layout == "standard":
            sales = CHANNELS[d.channel][0]
            rows[f"{sales}_sales"].append((d.item, d.order, date, d.quantity, d.net_paid, profit, d.ext_price))
            if d.return_amount is not None:
                rows[f"{sales}_returns"].append((d.item, d.order, d.return_quantity, d.return_amount))
        else:
            rows[OBT_TABLE].append(
                (d.item, d.channel, date, date, d.year, 12, d.item, 1, 2, 3, 4, parameters.category)
                + (d.quantity, d.net_paid, profit, d.ext_price, d.return_quantity, d.return_amount)
            )
    return rows


def _literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return str(value)


def load_case(execute: Execute, engine: str, layout: str, case: Case, parameters: Parameters) -> None:
    rows = fixture_rows(layout, case, parameters)
    for table, columns in fixture_tables(layout).items():
        money = "DECIMAL(15,2)" if case.label == "currency-adjacent-extreme" else "DECIMAL(7,2)"
        definition = ", ".join(f"{name} {money if kind == 'money' else kind}" for name, kind in columns)
        suffix = ""
        if engine in ("doris", "starrocks"):
            key = columns[0][0]
            suffix = f" DUPLICATE KEY({key}) DISTRIBUTED BY HASH({key}) BUCKETS 1 PROPERTIES ('replication_num' = '1')"
        execute(f"DROP TABLE IF EXISTS {table}")
        execute(f"CREATE TABLE {table} ({definition}){suffix}")
        if rows[table]:
            values = ", ".join("(" + ", ".join(map(_literal, row)) + ")" for row in rows[table])
            execute(f"INSERT INTO {table} VALUES {values}")


def _number(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def compare(case: Case, expected: list[Row], actual: Sequence[Row]) -> dict[str, Any]:
    if case.query == 75:
        expected_decisions = [tuple(map(_number, row)) for row in expected]
        actual_decisions = [tuple(map(_number, row)) for row in actual]
    else:
        expected_decisions = [(row[0], row[1], row[3], row[4]) for row in expected]
        actual_decisions = [(row[0], int(row[1]), int(row[3]), int(row[4])) for row in actual]
    outcome: dict[str, Any] = {
        "status": "match" if expected_decisions == actual_decisions else "deviation",
        "missing": [row for row in expected_decisions if row not in actual_decisions],
        "unexpected": [row for row in actual_decisions if row not in expected_decisions],
        "expected": expected_decisions,
        "actual": actual_decisions,
    }
    if case.query == 49:
        exact = {(row[0], row[1]): row[2] for row in expected}
        errors = [
            abs(Fraction(str(row[2])) - exact[row[0], int(row[1])]) for row in actual if (row[0], int(row[1])) in exact
        ]
        outcome["max_return_ratio_error"] = float(max(errors, default=Fraction(0)))
        outcome["actual_return_ratios"] = [(row[0], int(row[1]), str(row[2])) for row in actual]
    return outcome


def run_cases(
    execute: Execute, engine: str, rendered: dict[tuple[str, int], str], queries: Sequence[int]
) -> Iterable[dict[str, Any]]:
    parameters = drawn_parameters(rendered)
    for query in queries:
        cases = q75_cases(parameters.year) if query == 75 else q49_cases(parameters.year)
        for layout in LAYOUTS:
            for case in cases:
                load_case(execute, engine, layout, case, parameters)
                result = {"engine": engine, "layout": layout, "query": f"Q{query}", "case": case.label}
                try:
                    actual = execute(rendered[layout, query])
                except Exception as error:
                    result |= {"status": "error", "error": f"{type(error).__name__}: {error}"}
                else:
                    result |= compare(case, expected_rows(case, parameters), actual)
                yield result


@contextmanager
def connect(engine: str) -> Iterator[Execute]:
    host = os.environ.get("DECIMAL_PROBE_HOST", "localhost")
    default_port = {"trino": 18080, "presto": 18081, "doris": 19031, "starrocks": 19030}[engine]
    port = int(os.environ.get(f"{engine.upper()}_HOST_PORT", default_port))
    schema = f"decimal_probe_{uuid4().hex}"
    if engine in ("trino", "presto"):
        if engine == "trino":
            import trino as driver
        else:
            import prestodb as driver
        connection = driver.dbapi.connect(host=host, port=port, user="benchbox", catalog="memory", schema=schema)
    else:
        import pymysql

        connection = pymysql.connect(host=host, port=port, user="root", password="", autocommit=True)
    cursor = connection.cursor()

    def execute(sql: str) -> Sequence[Row]:
        cursor.execute(sql)
        return cursor.fetchall()

    memory = engine in ("trino", "presto")
    namespace = f"SCHEMA memory.{schema}" if memory else f"DATABASE {schema}"
    try:
        execute(f"CREATE {namespace}")
        try:
            if not memory:
                execute(f"USE {schema}")
            yield execute
        finally:
            if memory:
                for layout in LAYOUTS:
                    for table in fixture_tables(layout):
                        execute(f"DROP TABLE IF EXISTS memory.{schema}.{table}")
            execute(f"DROP {namespace}")
    finally:
        connection.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report Q75/Q49 decimal boundary decisions for one engine.")
    parser.add_argument("--engine", required=True, choices=sorted(ENGINE_QUERIES))
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args(argv)
    queries = ENGINE_QUERIES[arguments.engine]
    rendered = render_queries(arguments.engine, queries)
    for (layout, query), sql in rendered.items():
        print(f"PROBE-SQL {layout} Q{query} {sql}")
    results = []
    with connect(arguments.engine) as execute:
        for result in run_cases(execute, arguments.engine, rendered, queries):
            results.append(result)
            print("PROBE " + json.dumps(result, default=str), flush=True)
    for result in results:
        print(
            f"PROBE-SUMMARY {result['engine']} {result['layout']} {result['query']} {result['case']} {result['status']}"
        )
    if arguments.output:
        arguments.output.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
