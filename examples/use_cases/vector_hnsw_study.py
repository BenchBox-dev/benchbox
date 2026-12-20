from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Iterator, Literal, Self

import duckdb
import psutil
from pydantic import Field, PositiveFloat, PositiveInt, model_validator

from benchbox.core.vector_search.ann import load_vss
from benchbox.core.vector_search.queries import VectorSearchQueryManager
from benchbox.utils.clock import elapsed_seconds, mono_time
from examples.use_cases.vector_probe_study import Attempt, Plan, Record, measure, summarize
from examples.use_cases.vector_study_inputs import synthetic

PLAN = Plan(probes=20, passes=1, seed=42, dimensions=64, scale=0.001)


class Graph(Record):
    m: Literal[8, 16, 32] = 16
    construction: Literal[64, 128, 256] = 128
    m0: Literal[32] = 32

    @model_validator(mode="after")
    def one_factor(self) -> Self:
        if self.m != 16 and self.construction != 128:
            raise ValueError("Change only one graph parameter")
        return self

    def efforts(self) -> list[int]:
        return [64, 32, 128] if self == Graph() else [64]


GRAPHS = [Graph(), Graph(m=8), Graph(m=32), Graph(construction=64), Graph(construction=256)]


class Search(Record):
    effort: Literal[32, 64, 128]
    attempts: list[Attempt]

    @model_validator(mode="after")
    def complete(self) -> Self:
        if [a.probe for a in self.attempts] != PLAN.orders()[0] or any(a.status != "success" for a in self.attempts):
            raise ValueError("Missing or unsuccessful lookup in matched cohort")
        return self


class Build(Record):
    graph: Graph
    data_identity: str = Field(min_length=1)
    engine: str
    extension: str
    rows: PositiveInt
    copy_ms: PositiveFloat
    build_ms: PositiveFloat
    index_estimate_bytes: PositiveInt | None
    rss_before_bytes: PositiveInt
    rss_after_bytes: PositiveInt
    process_peak_bytes: PositiveInt | None
    searches: list[Search]

    @model_validator(mode="after")
    def check_efforts(self) -> Self:
        if [s.effort for s in self.searches] != self.graph.efforts():
            raise ValueError("Unmatched graph and search settings")
        return self


class Sweep(Record):
    kind: Literal["duckdb-hnsw-sweep-v1"] = "duckdb-hnsw-sweep-v1"
    protocol: Literal["exact-then-index-cosine-10-through-fetch"] = "exact-then-index-cosine-10-through-fetch"
    plan: Plan
    threads: Literal[1] = 1
    generator_version: str
    builds: list[Build]

    @model_validator(mode="after")
    def check_inputs(self) -> Self:
        if self.plan != PLAN or [b.graph for b in self.builds] != GRAPHS:
            raise ValueError("Incomplete one-factor study")
        if len({(b.engine, b.extension, b.data_identity, b.rows) for b in self.builds}) != 1:
            raise ValueError("Inputs or engine versions differ between builds")
        return self

    def table(self) -> list[dict]:
        return [
            {
                **build.model_dump(exclude={"searches"}),
                "effort": search.effort,
                **summarize([a.measurement for a in search.attempts if a.measurement is not None], distinct=True),
            }
            for build in self.builds
            for search in build.searches
        ]


def _peak_bytes() -> int | None:
    if sys.platform == "win32":
        return getattr(psutil.Process().memory_info(), "peak_wset", None)
    import resource

    high_water = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return high_water if sys.platform == "darwin" else high_water * 1024


@contextmanager
def _effort(conn: duckdb.DuckDBPyConnection, effort: int) -> Iterator[None]:
    if effort not in (32, 64, 128):
        raise ValueError("Unsupported search effort")
    setting = "SELECT value::BIGINT FROM duckdb_settings() WHERE name = 'hnsw_ef_search'"
    row = conn.execute(setting).fetchone()
    if row is None:
        raise ValueError("VSS does not expose the search override")
    saved = row[0]
    try:
        conn.execute(f"SET hnsw_ef_search = {int(effort)}")
        if conn.execute(setting).fetchone()[0] != effort:
            raise ValueError("Search override not applied")
        yield
    finally:
        conn.execute("RESET hnsw_ef_search" if saved is None else f"SET hnsw_ef_search = {int(saved)}")


def _index_estimate(conn: duckdb.DuckDBPyConnection, graph: Graph, rows: int) -> int | None:
    definition = conn.execute("SELECT sql FROM duckdb_indexes() WHERE index_name='benchbox_vector_hnsw'").fetchone()[0]
    options = dict(part.strip().lower().split(" = ") for part in definition.split("WITH (")[1].split(")")[0].split(","))
    expected = {
        "m": str(graph.m),
        "m0": str(graph.m0),
        "ef_construction": str(graph.construction),
        "metric": "'cosine'",
    }
    if any(options.get(key) != value for key, value in expected.items()):
        raise ValueError("Index definition does not match the requested HNSW parameters")
    if not conn.execute(
        "SELECT count(*) FROM duckdb_functions() WHERE function_name='pragma_hnsw_index_info'"
    ).fetchone()[0]:
        return None
    info = conn.execute(
        "SELECT count, dimensions, approx_memory_usage FROM pragma_hnsw_index_info() WHERE index_name='benchbox_vector_hnsw'"
    ).fetchone()
    if info is None:
        return None
    if info[:2] != (rows, PLAN.dimensions):
        raise ValueError("HNSW index coverage does not match the input")
    return info[2]


def _build(graph: Graph) -> Build:
    with duckdb.connect(config={"threads": 1}) as conn:
        load_vss(conn)
        extension = conn.execute(
            "SELECT extension_version FROM duckdb_extensions() WHERE extension_name='vss'"
        ).fetchone()[0]
        identity = synthetic(conn)
        rows = conn.execute("SELECT count(*) FROM vectors").fetchone()[0]
        candidate = VectorSearchQueryManager().get_query("Q5")
        process = psutil.Process()
        start = mono_time()
        conn.execute("CREATE TEMP TABLE benchbox_vector_ann AS SELECT id, embedding FROM vectors")
        copy_ms = elapsed_seconds(start) * 1000
        before = process.memory_info().rss
        start = mono_time()
        conn.execute(
            "CREATE INDEX benchbox_vector_hnsw ON temp.main.benchbox_vector_ann USING HNSW (embedding) "
            f"WITH (metric='cosine', M={graph.m}, M0={graph.m0}, ef_construction={graph.construction})"
        )
        build_ms = elapsed_seconds(start) * 1000
        after = process.memory_info().rss
        peak = _peak_bytes()
        estimate = _index_estimate(conn, graph, rows)
        searches = []
        for effort in graph.efforts():
            with _effort(conn, effort):
                attempts = [measure(conn, candidate, probe) for probe in PLAN.orders()[0]]
                searches.append(Search(effort=effort, attempts=attempts))
        return Build(
            graph=graph,
            data_identity=identity,
            rows=rows,
            engine=duckdb.__version__,
            extension=extension,
            copy_ms=copy_ms,
            build_ms=build_ms,
            index_estimate_bytes=estimate,
            rss_before_bytes=before,
            rss_after_bytes=after,
            process_peak_bytes=peak,
            searches=searches,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Vary one DuckDB HNSW setting at a time on identical probes")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output file")
    builds = []
    for graph in GRAPHS:
        with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
            builds.append(pool.submit(_build, graph).result())
    sweep = Sweep(plan=PLAN, builds=builds, generator_version=version("benchbox-datagen"))
    with args.output.open("x", encoding="utf-8") as out:
        out.write(sweep.model_dump_json(indent=2))
    print(json.dumps(Sweep.model_validate_json(args.output.read_bytes()).table(), indent=2))


if __name__ == "__main__":
    main()
