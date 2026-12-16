import itertools
import sqlite3
from decimal import Decimal

import duckdb
import pytest

from benchbox.core.read_primitives.pairs import select_pairs
from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_LINEITEM = (
    "l_orderkey INTEGER, l_partkey INTEGER, l_quantity DECIMAL(15,2), l_extendedprice DECIMAL(15,2), "
    "l_discount DECIMAL(15,2), l_shipdate DATE, l_shipmode VARCHAR, l_shipinstruct VARCHAR"
)
_PART = "p_partkey INTEGER, p_brand VARCHAR, p_container VARCHAR, p_size INTEGER"
_SHIP = ("AIR", "AIR REG", "RAIL")
_INSTRUCT = ("DELIVER IN PERSON", "NONE")


def _lineitem_rows():
    dates = ("1993-12-31", "1994-01-01", "1994-12-31", "1995-01-01")
    discounts = ("0.04", "0.05", "0.07", "0.08")
    quantities = ("1", "11", "20", "23", "24", "30", "50")
    rows = [
        (n, 1 + n % 3, q, "100.00" if n % 5 else None, d, s, _SHIP[(n // 3) % 3], _INSTRUCT[n % 2])
        for n, (q, d, s) in enumerate(itertools.product(quantities, discounts, dates))
    ]
    return rows


_PARTS = [
    (1, "Brand#12", "SM CASE", 5),
    (2, "Brand#23", "MED BOX", 10),
    (3, "Brand#34", "LG PACK", 15),
]


def _rows(connection, placeholder):
    connection.execute(f"CREATE TABLE lineitem ({_LINEITEM})")
    connection.execute(f"CREATE TABLE part ({_PART})")
    marks = ",".join([placeholder] * 8)
    for row in _lineitem_rows():
        connection.execute(f"INSERT INTO lineitem VALUES ({marks})", row)
    for row in _PARTS:
        connection.execute(f"INSERT INTO part VALUES ({','.join([placeholder] * 4)})", row)


def _duckdb(populated):
    connection = duckdb.connect()
    if populated:
        _rows(connection, "?")
    else:
        connection.execute(f"CREATE TABLE lineitem ({_LINEITEM})")
        connection.execute(f"CREATE TABLE part ({_PART})")
    return connection


def _sqlite(populated):
    connection = sqlite3.connect(":memory:")
    if populated:
        _rows(connection, "?")
    else:
        connection.execute(f"CREATE TABLE lineitem ({_LINEITEM})")
        connection.execute(f"CREATE TABLE part ({_PART})")
    return connection


def _scalar(connection, sql):
    value = connection.execute(sql).fetchall()[0][0]
    return None if value is None else round(Decimal(str(value)), 2)


def _oracle(query):
    revenue = Decimal(0)
    for _, key, quantity, price, discount, shipped, mode, instruction in _lineitem_rows():
        if price is None:
            continue
        if query == "havoc_q6_canonical":
            if shipped.startswith("1994") and discount in {"0.05", "0.07"} and int(quantity) < 24:
                revenue += Decimal(price) * Decimal(discount)
        elif (
            mode != "RAIL"
            and instruction == "DELIVER IN PERSON"
            and int(quantity) in range((1, 10, 20)[key - 1], (12, 21, 31)[key - 1])
        ):
            revenue += Decimal(price) * (1 - Decimal(discount))
    return revenue


@pytest.fixture(scope="module")
def havoc():
    return TPCHavocBenchmark(scale_factor=0.01, paired=True)


@pytest.mark.parametrize("dialect,make", [("duckdb", _duckdb), ("sqlite", _sqlite)])
@pytest.mark.parametrize("populated", [True, False])
def test_challenges_match_references_at_boundaries(havoc, dialect, make, populated):
    connection = make(populated)
    by_id = {probe.query_id: probe for probe in havoc.query_pairs()}
    checked = 0
    for challenge in (p for p in havoc.query_pairs() if p.reference_id):
        reference = by_id[challenge.reference_id]
        expected = _scalar(connection, havoc.translate_pair_query(reference, dialect))
        actual = _scalar(connection, havoc.translate_pair_query(challenge, dialect))
        assert actual == expected
        assert expected == (_oracle(reference.query_id) if populated else None)
        checked += 1
    assert checked == 2


def test_challenges_select_all_sql_and_dataframe_variants(havoc):
    for query, challenge_id in ((6, "havoc_q6_dashboard_bounds"), (19, "havoc_q19_repeated_join")):
        for key in (f"{query}_v4", f"Q{query}v10", f"{query}_V1"):
            selected = select_pairs(havoc, [key])
            assert [p.query_id for p in selected if p.reference_id] == [challenge_id]
    with pytest.raises(ValueError):
        select_pairs(havoc, ["6_v11"])


def test_diagnostic_ids_stay_out_of_the_ordinary_catalog(havoc):
    catalog = set(havoc.query_manager.get_all_queries())
    assert not catalog & {p.query_id for p in havoc.query_pairs()}


def test_challenge_filters_differ_from_references(havoc):
    q6 = {p.query_id: p.sql for p in havoc.query_pairs()}
    assert q6["havoc_q6_dashboard_bounds"].count("l_shipdate") > q6["havoc_q6_canonical"].count("l_shipdate")
    assert q6["havoc_q19_repeated_join"].count("p_partkey = l_partkey") == 3
    assert q6["havoc_q19_factored"].count("p_partkey = l_partkey") == 1
