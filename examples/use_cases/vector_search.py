from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from benchbox import VectorSearch
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.ann import prepare_ann
from benchbox.platforms.duckdb import DuckDBAdapter


def check_filter(connection: duckdb.DuckDBPyConnection, ids: list[int], categories: list[str], limit: int) -> None:
    eligible, matched = connection.execute(
        "SELECT count(*), count(*) FILTER (WHERE id IN (SELECT unnest(?))) "
        "FROM vectors WHERE category IN (SELECT unnest(?))",
        [ids, categories],
    ).fetchall()[0]
    if matched != len(ids) or matched != min(eligible, limit):
        raise ValueError(f"Expected the top {limit} from {eligible} eligible vectors; {matched} IDs matched")
    print(f"  {matched} of {eligible} eligible vectors in {', '.join(categories)}")


def inspect_neighbors(benchmark: VectorSearch, connection: duckdb.DuckDBPyConnection) -> None:
    for query in ("Q1", "Q2", "Q3", "Q4", "Q6"):
        rows = connection.execute(benchmark.get_query(query)).fetchall()
        benchmark.validate_query_result(query, rows)
        ids = [row[0] for row in rows]
        print(f"{query}: {len(ids)} rows; first IDs: {ids[:5]}")
        if query == "Q3":
            check_filter(connection, ids, ["category_01"], 10)
        elif query == "Q6":
            check_filter(connection, ids, ["category_01", "category_02", "category_03"], 20)

    try:
        with prepare_ann(connection, benchmark.get_query("Q5"), benchmark.get_query("Q1")) as probe:
            rows = connection.execute(probe.sql).fetchall()
            recall = probe.score(rows)
            matches = set(probe.reference).intersection(row[0] for row in rows)
            print(f"Q5: HNSW_INDEX_SCAN; shared IDs: {sorted(matches)}; recall@10: {recall:.0%}")
    except QuerySkippedError as exc:
        print(f"Q5: SKIPPED: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect exact, filtered and approximate DuckDB neighbors at SF 0.01")
    parser.add_argument("--dimensions", type=int, choices=(64, 128, 384, 768, 1536), default=64)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="vector-search-") as directory, duckdb.connect() as connection:
        benchmark = VectorSearch(scale_factor=0.01, dimensions=args.dimensions, output_dir=directory)
        benchmark.generate_data()
        adapter = DuckDBAdapter()
        adapter.create_schema(benchmark, connection)
        adapter.load_data(benchmark, connection, Path(directory))
        inspect_neighbors(benchmark, connection)


if __name__ == "__main__":
    main()
