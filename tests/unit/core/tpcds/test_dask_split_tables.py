from __future__ import annotations

from datetime import date

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

pd = pytest.importorskip("pandas")
dd = pytest.importorskip("dask.dataframe")

KEYS = ["k1", "k2", "k3", "k4", "k5"]
GROUPED_ROWS = {
    **{key: ["a", "b", "c", "a", "b", "c"] for key in KEYS},
    "v": [1, 2, 3, 4, 5, 6],
}


def _context(**tables):
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    ctx = DaskDataFrameAdapter(execution_engine="threaded").create_context()
    for name, data in tables.items():
        ctx.register_table(name, dd.from_pandas(pd.DataFrame(data), npartitions=3))
    return ctx


def _rows(result):
    from benchbox.core.equivalence.dataframe_surface import materialize_rows

    return materialize_rows(result.compute() if hasattr(result, "compute") else result)


def _query(query_id, ctx):
    from benchbox.core.tpcds.dataframe_queries.registry import get_tpcds_query

    return _rows(get_tpcds_query(query_id).get_impl_for_family("pandas")(ctx))


@pytest.mark.parametrize(
    "sizes",
    [
        lambda ctx: ctx.groupby_size(ctx.get_table("t"), KEYS, name="cnt"),
        lambda ctx: ctx.get_table("t").groupby(KEYS, as_index=False).size().rename(columns={"size": "cnt"}),
    ],
    ids=["context", "groupby"],
)
def test_columns_of_a_many_key_group_size_can_be_selected(sizes):
    result = sizes(_context(t=GROUPED_ROWS))
    result["again"] = result["cnt"]

    rows = _rows(result[["k1", "again"]].sort_values(["k1"]))

    assert rows == [("a", 2), ("b", 2), ("c", 2)]


def test_window_total_over_a_many_key_aggregate():
    ctx = _context(t=GROUPED_ROWS)
    grouped = ctx.get_table("t").groupby(KEYS, as_index=False, dropna=False).agg(total=("v", "sum"))
    grouped["overall"] = grouped.groupby("k1", dropna=False)["total"].transform("sum")

    rows = _rows(grouped[["k1", "total", "overall"]].sort_values(["k1"]))

    assert rows == [("a", 5, 5), ("b", 7, 7), ("c", 9, 9)]


@pytest.mark.parametrize("partitions", [1, 3, 40])
def test_distinct_counts_keep_missing_keys_and_groups_without_values(partitions):
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    rows = pd.DataFrame({"k": ["a", None, "a", "b", None, "a"] * 20, "v": [1.0, 2.0, 3.0, None, 2.0, 1.0] * 20})
    ctx = DaskDataFrameAdapter(execution_engine="threaded").create_context()
    ctx.register_table("t", dd.from_pandas(rows, npartitions=partitions, sort=False))

    counted = (
        ctx.get_table("t").groupby("k", as_index=False, dropna=False).agg(distinct=("v", "nunique"), n=("v", "size"))
    )

    found = {None if pd.isna(key) else key: (distinct, n) for key, distinct, n in _rows(counted)}
    assert found == {"a": (2, 60), "b": (0, 20), None: (1, 40)}


def test_sort_by_a_text_column_with_missing_values():
    ctx = _context(t={"name": ["d", None, "b", "a", None, "c"], "n": [1, 2, 3, 4, 5, 6]})

    rows = _rows(ctx.get_table("t").sort_values(["name", "n"], na_position="last").head(5))

    assert [row[1] for row in rows] == [4, 3, 6, 1, 2]


def _channel_tables(year, month, offset):
    sales = {}
    for prefix, table, address in (
        ("ss", "store_sales", "ss_addr_sk"),
        ("cs", "catalog_sales", "cs_bill_addr_sk"),
        ("ws", "web_sales", "ws_bill_addr_sk"),
    ):
        sales[table] = {
            f"{prefix}_item_sk": [1, 2, 3],
            f"{prefix}_sold_date_sk": [1, 1, 1],
            address: [1, 1, 1],
            f"{prefix}_ext_sales_price": [10.0, 20.0, 40.0],
        }
    return {
        **sales,
        "item": {
            "i_item_sk": [1, 2, 3],
            "i_item_id": ["x", "y", "z"],
            "i_manufact_id": [7, 8, 9],
            "i_category": ["Books", "Books", "Other"],
            "i_color": ["orchid", "lace", "red"],
        },
        "date_dim": {"d_date_sk": [1], "d_year": [year], "d_moy": [month]},
        "customer_address": {"ca_address_sk": [1], "ca_gmt_offset": [offset]},
    }


@pytest.mark.parametrize(
    ("query_id", "period", "expected"),
    [
        ("Q33", (1999, 3, -5.0), [(7, 30.0), (8, 60.0)]),
        ("Q56", (2000, 1, -8.0), [("x", 30.0), ("y", 60.0)]),
    ],
)
def test_channel_sales_filtered_by_items_from_a_split_table(query_id, period, expected):
    assert _query(query_id, _context(**_channel_tables(*period))) == expected


def _cross_channel_tables():
    def sales(prefix, rows):
        item, day, quantity = zip(*rows)
        return {
            f"{prefix}_item_sk": list(item),
            f"{prefix}_sold_date_sk": list(day),
            f"{prefix}_quantity": list(quantity),
            f"{prefix}_list_price": [10.0] * len(rows),
        }

    return {
        "store_sales": sales("ss", [(1, 1, 1), (1, 2, 30), (1, 3, 40), (1, 4, 30), (2, 2, 50)]),
        "catalog_sales": sales("cs", [(1, 1, 1), (1, 2, 30)]),
        "web_sales": sales("ws", [(1, 1, 1), (1, 2, 30)]),
        "item": {
            "i_item_sk": [1, 2, 3],
            "i_brand_id": [1, 2, 3],
            "i_class_id": [1, 2, 3],
            "i_category_id": [1, 2, 3],
        },
        "date_dim": {
            "d_date_sk": [1, 2, 3, 4],
            "d_year": [1998, 2000, 1999, 1998],
            "d_moy": [1, 11, 12, 12],
            "d_dom": [1, 1, 16, 16],
            "d_week_seq": [1, 2, 3, 4],
        },
    }


def test_q14_keeps_only_items_sold_in_every_channel():
    rows = _query("Q14", _context(**_cross_channel_tables()))

    assert len(rows) == 13
    assert {row[4] for row in rows if row[0] is not None} == {300.0}
    assert [row[4:] for row in rows if row[0] is None] == [(900.0, 3)]


def test_q14b_compares_the_same_week_of_two_years():
    rows = _query("Q14b", _context(**_cross_channel_tables()))

    assert rows == [("store", 1, 1, 1, 400.0, 1, "store", 1, 1, 1, 300.0, 1)]


def test_q21_with_partitions_that_join_to_nothing():
    dates = pd.array([date(1998, 4, 1), date(1998, 4, 10)], dtype="date32[pyarrow]")
    ctx = _context(
        inventory={
            "inv_date_sk": [1, 2, 1, 2, 1, 2],
            "inv_item_sk": [1, 1, 9, 9, 9, 9],
            "inv_warehouse_sk": [1] * 6,
            "inv_quantity_on_hand": [10, 12, 1, 1, 1, 1],
        },
        warehouse={"w_warehouse_sk": [1], "w_warehouse_name": ["main"]},
        item={"i_item_sk": [1], "i_item_id": ["x"], "i_current_price": [1.0]},
        date_dim={"d_date_sk": [1, 2], "d_date": dates},
    )

    assert _query("Q21", ctx) == [("main", "x", 10, 12)]
