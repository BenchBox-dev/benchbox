from __future__ import annotations

import math
import sys
import tempfile
from pathlib import Path
from typing import Any

import duckdb

import benchbox
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpcds_obt.dataframe_queries import OBT_TABLE, REGISTRY
from benchbox.platforms import get_dataframe_adapter


def _rows(frame: Any) -> list[tuple[Any, ...]]:
    collected = frame.collect().to_pandas() if hasattr(frame, "collect") else frame
    return list(collected.itertuples(index=False, name=None))


def _same(left: Any, right: Any) -> bool:
    if left != left or right != right or left is None or right is None:
        return (left != left or left is None) and (right != right or right is None)
    if isinstance(left, str) or isinstance(right, str):
        return left == right
    return math.isclose(float(left), float(right), rel_tol=1e-10)


def main(scale: float) -> None:
    print("SRC", benchbox.__file__)
    with tempfile.TemporaryDirectory(prefix="obttext-") as tmp:
        benchmark = TPCDSOBTBenchmark(scale_factor=scale, output_dir=Path(tmp) / "data")
        benchmark.generate_data()
        source = benchmark.tables[OBT_TABLE]
        source = source[0] if isinstance(source, list) else source
        text = Path(tmp) / "obt.csv"
        columns = benchmark.get_dataframe_load_columns(OBT_TABLE)
        select = "*" if columns is None else ", ".join(f'"{name}"' for name in columns)
        with duckdb.connect() as connection:
            query = f"SELECT {select} FROM read_parquet('{source}')"
            declared = [(row[0], row[1]) for row in connection.execute(f"DESCRIBE {query}").fetchall()]
            connection.execute(f"COPY ({query}) TO '{text}' (FORMAT csv, DELIMITER '|', HEADER false, NULLSTR '')")
        pandas, polars = get_dataframe_adapter("pandas-df"), get_dataframe_adapter("polars-df")
        ctx, exact = pandas.create_context(), polars.create_context()
        frame = pandas.read_csv(
            text,
            delimiter="|",
            header=None,
            names=[name for name, _ in declared],
            null_marker="",
            column_types=[kind for _, kind in declared],
        )
        money = [name for name, kind in declared if kind.startswith("DECIMAL")]
        print("MONEY", len(money), {str(frame[name].dtype) for name in money}, "ROWS", len(frame))
        ctx.register_table(OBT_TABLE, frame)
        exact.register_table(OBT_TABLE, polars.read_parquet(source))
        bad = 0
        queries = REGISTRY.get_all_queries()
        for query in queries:
            actual, wanted = _rows(query.pandas_impl(ctx)), _rows(query.expression_impl(exact))
            pairs = zip(sorted(actual, key=repr), sorted(wanted, key=repr))
            if len(actual) != len(wanted) or not all(
                _same(a, w) for row, other in pairs for a, w in zip(row, other, strict=True)
            ):
                bad += 1
                print("BAD", query.query_id, actual[:2], wanted[:2])
        print("TEXT obt", scale, "queries", len(queries), "differ", bad)
    if bad:
        raise SystemExit(1)


if __name__ == "__main__":
    main(float(sys.argv[1]))
