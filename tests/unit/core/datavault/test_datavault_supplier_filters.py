from __future__ import annotations

from datetime import date

import pytest

from benchbox.core.datavault.queries import DataVaultQueryManager
from tests.fixtures.dataframe_parity import build_context, result_rows

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LARGE_TABLES = ("link_part_supplier", "sat_partsupp", "link_lineitem", "sat_lineitem")
LAYOUTS = {
    "pandas": ("pandas", 1, 1),
    "dask-single": ("dask", 1, 1),
    "dask-all-split": ("dask", 3, 3),
    "dask-large-split": ("dask", 1, 3),
}


def _tables():
    import pandas as pd
    import pyarrow as pa

    links = [
        ("ps1", "p1", "s1"),
        ("ps2", "p1", "s3"),
        ("ps3", "p1", "s2"),
        ("ps4", "p2", "s1"),
        ("ps5", "p2", "s3"),
        ("ps6", "p2", "s4"),
        ("ps7", "p3", "s3"),
        ("ps8", "p3", "s5"),
        ("ps9", "p4", "s2"),
    ]
    lines = [
        ("l1", "p1", "s1", 4),
        ("l2", "p1", "s2", 100),
        ("l3", "p2", "s1", 6),
        ("l4", "p1", "s3", 2),
        ("l5", "p2", "s4", 30),
        ("l6", "p1", "s1", 5),
        ("l7", "p4", "s2", 1),
        ("l8", "p2", "s4", 20),
    ]
    parts = ["p1", "p2", "p3", "p4"]
    suppliers = ["s1", "s2", "s3", "s4", "s5"]

    def frame(**columns):
        return pd.DataFrame(columns)

    return {
        "hub_part": frame(hk_part=parts),
        "sat_part": frame(
            hk_part=parts,
            p_name=["forest a", "forest b", "forest c", "navy d"],
            p_brand=["Brand#11", "Brand#11", "Brand#12", "Brand#45"],
            p_type=["SMALL TIN", "SMALL TIN", "LARGE TIN", "SMALL TIN"],
            p_size=[49, 49, 14, 49],
            load_end_dts=[None] * 4,
        ),
        "hub_supplier": frame(hk_supplier=suppliers),
        "sat_supplier": frame(
            hk_supplier=[*suppliers, "s1"],
            s_name=["S1", "S2", "S3", "S4", "S5", "S1 old"],
            s_address=["A1", "A2", "A3", "A4", "A5", "A0"],
            s_comment=["ok", "ok", "Customer x Complaints", "ok", "ok", "Customer old Complaints"],
            load_end_dts=[None] * 5 + [date(1993, 1, 1)],
        ),
        "hub_nation": frame(hk_nation=["n1", "n2"]),
        "sat_nation": frame(hk_nation=["n1", "n2"], n_name=["CANADA", "PERU"], load_end_dts=[None] * 2),
        "link_supplier_nation": frame(hk_supplier=suppliers, hk_nation=["n1", "n1", "n2", "n1", "n1"]),
        "link_part_supplier": pd.DataFrame(links, columns=["hk_part_supplier", "hk_part", "hk_supplier"]),
        "sat_partsupp": frame(
            hk_part_supplier=[link[0] for link in links],
            ps_availqty=[50, 10, 10, 50, 50, 10, 50, 50, 50],
            load_end_dts=[None] * len(links),
        ),
        "link_lineitem": pd.DataFrame(
            [line[:3] for line in lines], columns=["hk_lineitem_link", "hk_part", "hk_supplier"]
        ),
        "sat_lineitem": frame(
            hk_lineitem_link=[line[0] for line in lines],
            l_quantity=[line[3] for line in lines],
            l_shipdate=pd.array([date(1994, 6, 1)] * len(lines), dtype=pd.ArrowDtype(pa.date32())),
            load_end_dts=[None] * len(lines),
        ),
    }


def _duckdb_rows(query_id, tables):
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect() as connection:
        for name, frame in tables.items():
            connection.register(name, frame)
        return connection.execute(DataVaultQueryManager().get_query(query_id)).fetchall()


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("query_id", [16, 20])
def test_supplier_filters_match_duckdb(query_id, layout):
    from benchbox.core.datavault.dataframe_queries import queries

    family, small_partitions, large_partitions = LAYOUTS[layout]
    tables = _tables()
    ctx = build_context(family, tables, npartitions=small_partitions)
    if large_partitions != small_partitions:
        import dask.dataframe as dd

        for name in LARGE_TABLES:
            ctx.register_table(name, dd.from_pandas(tables[name], npartitions=large_partitions))

    expected = _duckdb_rows(query_id, tables)
    result = getattr(queries, f"q{query_id}_pandas_impl")(ctx)

    assert expected
    assert result_rows(result) == expected
