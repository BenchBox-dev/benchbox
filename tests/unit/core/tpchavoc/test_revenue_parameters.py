from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from benchbox.core.tpch.dataframe_queries import get_tpch_parameters, parameter_scope, seeded_parameter_overrides
from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark
from benchbox.core.tpchavoc.dataframe_queries import get_query
from benchbox.core.tpchavoc.revenue import revenue_inputs, revenue_scope

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.qgen]


@pytest.fixture(scope="module")
def havoc():
    return TPCHavocBenchmark(scale_factor=0.01, paired=True)


def _tables(q6, q19):
    start, end = q6["start_date"], q6["end_date"]
    low, high = q6["discount_low"], q6["discount_high"]
    limit = q6["quantity_limit"]
    lines = [
        (0, start, low, limit - 1),
        (0, end - timedelta(days=1), high, limit - 1),
        (0, end, low, limit - 1),
        (0, start - timedelta(days=1), low, limit - 1),
        (0, start, low, limit),
        (0, start, None, limit - 1),
    ]
    for i in (1, 2, 3):
        qty = q19[f"quantity{i}"]
        lines.extend((i, end, 0.1, q) for q in (qty - 1, qty, qty + 10, qty + 11))
    lineitem = {
        "l_orderkey": list(range(len(lines))),
        "l_linenumber": [1] * len(lines),
        "l_partkey": [r[0] for r in lines],
        "l_shipdate": [r[1] for r in lines],
        "l_discount": [r[2] for r in lines],
        "l_quantity": [r[3] for r in lines],
        "l_extendedprice": [100.0] * len(lines),
        "l_shipmode": ["AIR"] * len(lines),
        "l_shipinstruct": ["DELIVER IN PERSON"] * len(lines),
    }
    part = {
        "p_partkey": [1, 2, 3],
        "p_brand": [q19[f"brand{i}"] for i in (1, 2, 3)],
        "p_container": ["SM CASE", "MED BOX", "LG PACK"],
        "p_size": [5, 10, 15],
    }
    return {"lineitem": lineitem, "part": part}


def _frame_value(impl, ctx):
    frame = impl(ctx)
    frame = getattr(frame, "native", frame)
    return frame.collect().item() if hasattr(frame, "collect") else frame.iloc[0, 0]


@pytest.mark.parametrize("backend", ["legacy", "native"])
@pytest.mark.parametrize("seed,stream", [(None, 0), (42, 0), (4242, 1)])
def test_scored_and_paired_revenue_uses_stream_parameters(backend, seed, stream):
    from benchbox.utils.native_datagen import bind_datagen_backend

    havoc = TPCHavocBenchmark(scale_factor=0.01, paired=True)
    version = pytest.importorskip("benchbox_datagen").__version__ if backend == "native" else None
    bind_datagen_backend(havoc, backend, version)
    pd = pytest.importorskip("pandas")
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    with seeded_parameter_overrides(seed, 0.01, stream, backend):
        q6, q19 = get_tpch_parameters(6), get_tpch_parameters(19)
    tables = _tables(q6, q19)
    expected = {6: 100 * (q6["discount_low"] + q6["discount_high"]), 19: 540.0}
    contexts = {
        "pandas": PandasDataFrameAdapter().create_context(),
        "expression": PolarsDataFrameAdapter().create_context(),
    }
    with duckdb.connect(config={"threads": 1}) as db, revenue_scope(havoc, seed, 0.01, stream):
        for name, columns in tables.items():
            frame = pd.DataFrame(columns)
            db.register(name, frame)
            contexts["pandas"].register_table(name, frame)
            contexts["expression"].register_table(name, pl.LazyFrame(columns))
        assert get_tpch_parameters(6) == q6
        assert get_tpch_parameters(19) == q19
        assert revenue_inputs()["6"]["start_date"] == q6["start_date"].isoformat()
        for number, value in expected.items():
            for variant in range(1, 11):
                sql = havoc.get_query(f"{number}_v{variant}", dialect="duckdb")
                assert db.execute(sql).fetchone()[0] == pytest.approx(value)
                query = get_query(f"Q{number}v{variant}")
                for family, ctx in contexts.items():
                    assert _frame_value(getattr(query, f"{family}_impl"), ctx) == pytest.approx(value)
        for probe in havoc.query_pairs():
            number = 6 if probe.query_id.startswith("havoc_q6_") else 19
            assert db.execute(havoc.translate_pair_query(probe, "duckdb")).fetchone()[0] == pytest.approx(
                expected[number]
            )
            for family, ctx in contexts.items():
                assert _frame_value(havoc.pair_frame_impl(probe, family), ctx) == pytest.approx(expected[number])
    if seed is not None:
        for number, value in expected.items():
            sql = havoc.get_query(f"{number}_v1", seed=seed + 1000 * stream, dialect="duckdb")
            with duckdb.connect(config={"threads": 1}) as db:
                for name, columns in tables.items():
                    db.register(name, pd.DataFrame(columns))
                assert db.execute(sql).fetchone()[0] == pytest.approx(value)


def test_explicit_bounds_override_defaults_and_remain_redundant(havoc):
    overrides = {6: {"start_date": date(1997, 1, 1), "end_date": date(1998, 1, 1), "quantity_limit": 72}}
    with parameter_scope(overrides, 0.01), duckdb.connect() as db:
        db.execute(
            "CREATE TABLE lineitem AS SELECT DATE '1997-07-11' l_shipdate, 0.06 l_discount, 60 l_quantity, 100 l_extendedprice"
        )
        for probe in havoc.query_pairs()[:2]:
            assert db.execute(havoc.translate_pair_query(probe, "duckdb")).fetchone() == (Decimal("6.00"),)
        sql = havoc.get_query("6_v1", params={"quantity_limit": 59}, dialect="duckdb")
        assert db.execute(sql).fetchone() == (None,)
        case_sql = havoc.get_query("6_v10", params={"quantity_limit": 59}, dialect="duckdb")
        assert db.execute(case_sql).fetchone() == (0,)
