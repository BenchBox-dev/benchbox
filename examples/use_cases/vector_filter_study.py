from __future__ import annotations

import argparse
import json
import math
import random
import re
import struct
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any, Literal, Self

import duckdb
from pydantic import Field, PositiveInt, ValidationError, model_validator

from benchbox.core.vector_search.ann import verify_exact_scan
from benchbox.core.vector_search.generator import NUM_QUERY_VECTORS
from benchbox.core.vector_search.oracle import ExactNeighbors, exact_neighbors
from benchbox.core.vector_search.queries import _CANONICAL
from benchbox.core.vector_search.schema import get_all_create_table_sql
from benchbox.core.vector_search.workload import QUERIES, VectorQuery
from examples.use_cases.vector_probe_study import Plan, Record

K = QUERIES["Q3"].k
DIMENSIONS = 64
SCALE = 0.001
NORM_TOLERANCE = 1e-5
RELATIVE_SELECTIVITY_TOLERANCE = 0.25
MAX_FILTER_CATEGORIES = 32
CATEGORY_NAME = re.compile(r"^[a-z0-9_]{1,50}$")
LEVELS = (("sparse", 0.2), ("intermediate", 0.4), ("broad", 0.8))
LevelName = Literal["sparse", "intermediate", "broad"]
FILTERED_ANN_REASON = "Q5 HNSW candidate has no category predicate; recall under filters is not measured"
EDGE_CASES = (
    ("empty", ["category_absent"], 5),
    ("few", ["category_few"], 5),
    ("boundary", ["category_few"], 3),
    ("ties", ["category_tie"], 5),
)
EDGE_ROWS = {"category_main": 12, "category_few": 3, "category_tie": 8}
EDGE_PROBES = 3
INVALID_FILTERS = {
    "empty-name": [""],
    "quote-injection": ["category_01' OR '1'='1"],
    "duplicate": ["category_01", "category_01"],
    "unsorted": ["category_02", "category_01"],
    "oversized": ["c" * 51],
    "uppercase": ["Category_01"],
}
PRESETS: dict[str, dict[str, float | int]] = {
    "clustered": {"clusters": 16, "separation": 3.0, "categories": 16, "correlation": 0.9, "skew": 0.0},
    "skewed": {"clusters": 16, "separation": 3.0, "categories": 16, "correlation": 0.9, "skew": 1.2},
}
REGIME_NAMES = ["baseline", "clustered", "skewed"]
CELL_DESIGN = [("unfiltered", None)] + [(kind, level) for level, _ in LEVELS for kind in ("multi", "collapsed")]
SCORE_TOLERANCE = 2e-6
TARGETS = dict(LEVELS)


class Filter(Record):
    categories: list[str]

    @model_validator(mode="after")
    def check_categories(self) -> Self:
        names = self.categories
        if len(names) > MAX_FILTER_CATEGORIES:
            raise ValueError("Too many filter categories")
        if any(not CATEGORY_NAME.fullmatch(name) for name in names):
            raise ValueError("Category names must match [a-z0-9_]{1,50}")
        if any(a >= b for a, b in zip(names, names[1:], strict=False)):
            raise ValueError("Category names must be unique and sorted")
        return self

    @property
    def kind(self) -> Literal["unfiltered", "single", "multi"]:
        if not self.categories:
            return "unfiltered"
        return "single" if len(self.categories) == 1 else "multi"


class Geometry(Record):
    rows: PositiveInt
    dimensions: Literal[64]
    clusters: int = Field(ge=2, le=64)
    separation: float = Field(gt=0, le=20)
    categories: int = Field(ge=2, le=64)
    correlation: float = Field(ge=0, le=1)
    skew: float = Field(ge=0, le=4)


class Observation(Record):
    cluster_sizes: list[int]
    center_cosine_mean: float
    center_cosine_max: float
    within_cosine_mean: float
    category_agreement: float = Field(ge=0, le=1)


class CorpusStats(Record):
    rows: PositiveInt
    categories: dict[str, int]
    top_share: float = Field(gt=0, le=1)
    effective_categories: float = Field(ge=1)
    norm_min: float
    norm_max: float
    distance_mean: float
    distance_stdev: float = Field(ge=0)
    distance_min: float
    distance_max: float
    nearest_distance_mean: float
    kth_distance_mean: float
    neighbor_category_agreement: float = Field(ge=0, le=1)
    chance_category_agreement: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def check_stats(self) -> Self:
        if sum(self.categories.values()) != self.rows or any(n < 1 for n in self.categories.values()):
            raise ValueError("Category frequencies must cover every row")
        if not self.distance_min <= self.nearest_distance_mean <= self.kth_distance_mean <= self.distance_max:
            raise ValueError("Neighbor distances must fall inside the observed distance range")
        if abs(self.norm_min - 1) > NORM_TOLERANCE or abs(self.norm_max - 1) > NORM_TOLERANCE:
            raise ValueError("Vectors must be unit norm")
        if not math.isclose(self.top_share, max(self.categories.values()) / self.rows):
            raise ValueError("Top category share disagrees with frequencies")
        return self


class Lookup(Record):
    probe: PositiveInt
    ids: list[int]
    scores: list[float]
    eligible: int = Field(ge=0)
    tied_cutoff: bool

    @model_validator(mode="after")
    def check_lookup(self) -> Self:
        if len(self.ids) != len(self.scores) or len(set(self.ids)) != len(self.ids):
            raise ValueError("Lookups need one score per distinct neighbor")
        if any(a < b for a, b in zip(self.scores, self.scores[1:], strict=False)):
            raise ValueError("Neighbors must be ordered by descending similarity")
        if len(self.ids) > self.eligible:
            raise ValueError("Returned more neighbors than eligible rows")
        return self


class Cell(Record):
    kind: Literal["unfiltered", "multi", "collapsed"]
    level: LevelName | None
    filter: Filter
    k: PositiveInt
    requested_fraction: float | None
    requested_count: int | None
    tolerance: float | None
    actual_count: int = Field(ge=0)
    actual_fraction: float = Field(ge=0, le=1)
    lookups: list[Lookup]

    @model_validator(mode="after")
    def check_cell(self) -> Self:
        if self.filter.kind != ("unfiltered" if self.kind == "unfiltered" else "multi"):
            raise ValueError("Filter categories disagree with the cell kind")
        targeted = (self.level, self.requested_fraction, self.requested_count, self.tolerance)
        if (self.kind == "unfiltered") != (self.level is None) or any(v is None for v in targeted) != (
            self.level is None
        ):
            raise ValueError("Only filtered cells carry a selectivity target")
        if self.level is not None:
            if self.requested_fraction != TARGETS[self.level] or not math.isclose(
                self.tolerance, RELATIVE_SELECTIVITY_TOLERANCE * self.requested_fraction
            ):
                raise ValueError("Selectivity target or tolerance differs from the study levels")
            if abs(self.actual_fraction - self.requested_fraction) > self.tolerance:
                raise ValueError("Eligible fraction is outside the selectivity tolerance")
        if not self.lookups:
            raise ValueError("Cells need lookups")
        for lookup in self.lookups:
            if lookup.eligible != self.actual_count or len(lookup.ids) != min(self.k, lookup.eligible):
                raise ValueError("Lookup counts disagree with the eligible rows")
        return self


class RegimeRun(Record):
    name: Literal["baseline", "clustered", "skewed"]
    data_identity: str = Field(min_length=1)
    content_digest: str = Field(min_length=64, max_length=64)
    rows: PositiveInt
    dimensions: Literal[64]
    geometry: Geometry | None
    observation: Observation | None
    stats: CorpusStats
    cells: list[Cell]

    @model_validator(mode="after")
    def check_regime(self) -> Self:
        if (self.name == "baseline") != (self.geometry is None) or (self.geometry is None) != (
            self.observation is None
        ):
            raise ValueError("Only generated regimes carry geometry")
        if self.geometry is not None and (
            self.geometry.rows != self.rows or self.geometry.dimensions != self.dimensions
        ):
            raise ValueError("Geometry disagrees with the corpus")
        if self.stats.rows != self.rows:
            raise ValueError("Statistics describe a different corpus")
        if [(c.kind, c.level) for c in self.cells] != CELL_DESIGN:
            raise ValueError("Cells must follow the study design")
        for multi, collapsed in zip(self.cells[1::2], self.cells[2::2], strict=True):
            if collapsed.filter != multi.filter or collapsed.actual_count != multi.actual_count:
                raise ValueError("Collapsed cells must select the same categories as their multi-category cell")
            for a, b in zip(multi.lookups, collapsed.lookups, strict=True):
                same_scores = len(a.scores) == len(b.scores) and all(
                    math.isclose(x, y, abs_tol=SCORE_TOLERANCE) for x, y in zip(a.scores, b.scores, strict=True)
                )
                if a.probe != b.probe or not same_scores or (not a.tied_cutoff and a.ids != b.ids):
                    raise ValueError("Collapsed and multi-category predicates returned different neighbors")
        for cell in self.cells:
            expected = sum(self.stats.categories.get(name, 0) for name in cell.filter.categories)
            if cell.kind == "unfiltered":
                expected = self.rows
            if cell.actual_count != expected or not math.isclose(cell.actual_fraction, expected / self.rows):
                raise ValueError("Eligible counts disagree with category frequencies")
            if cell.requested_count is not None and cell.requested_count != round(cell.requested_fraction * self.rows):
                raise ValueError("Requested count disagrees with the corpus size")
        return self

    def design(self) -> dict[str, Any]:
        return self.model_dump(exclude={"cells": {"__all__": {"lookups"}}})

    def require_match(self, other: Self) -> None:
        if self.name != other.name:
            raise ValueError(f"Cannot compare across regimes: {self.name} vs {other.name}")
        if self.design() != other.design():
            raise ValueError(f"Regime {self.name} data or design differ")


class EdgeCase(Record):
    name: Literal["empty", "few", "boundary", "ties"]
    filter: Filter
    k: PositiveInt
    eligible: int = Field(ge=0)
    lookups: list[Lookup]

    @model_validator(mode="after")
    def check_case(self) -> Self:
        if not self.lookups or any(
            lookup.eligible != self.eligible or len(lookup.ids) != min(self.k, self.eligible) for lookup in self.lookups
        ):
            raise ValueError("Edge lookups disagree with the eligible rows")
        shapes = {
            "empty": self.eligible == 0,
            "few": 0 < self.eligible < self.k,
            "boundary": self.eligible == self.k,
            "ties": self.eligible > self.k and all(lookup.tied_cutoff for lookup in self.lookups),
        }
        if not shapes[self.name]:
            raise ValueError(f"Edge case {self.name} does not exercise its condition")
        return self


class Rejection(Record):
    label: str
    categories: list[str]

    @model_validator(mode="after")
    def check_rejected(self) -> Self:
        try:
            Filter(categories=self.categories)
        except ValidationError:
            return self
        raise ValueError(f"Filter {self.label} is valid but recorded as rejected")


class EdgeRun(Record):
    data_identity: str = Field(min_length=1)
    content_digest: str = Field(min_length=64, max_length=64)
    rows: PositiveInt
    cases: list[EdgeCase]
    invalid_filters: list[Rejection]

    @model_validator(mode="after")
    def check_edges(self) -> Self:
        if [(c.name, c.filter.categories, c.k) for c in self.cases] != [(n, c, k) for n, c, k in EDGE_CASES]:
            raise ValueError("Edge cases must follow the study design")
        if [(r.label, r.categories) for r in self.invalid_filters] != list(INVALID_FILTERS.items()):
            raise ValueError("Invalid filters must follow the study design")
        return self


class Study(Record):
    kind: Literal["vector-filter-v1"]
    plan: Plan
    protocol: Literal["exact-oracle-filtered-cosine-one-connection-per-regime"]
    filtered_ann: Literal["unsupported"]
    filtered_ann_reason: str
    benchbox_version: str
    duckdb_version: str
    datagen_version: str
    regimes: list[RegimeRun]
    edges: EdgeRun

    @model_validator(mode="after")
    def check_study(self) -> Self:
        require_plan(self.plan)
        if self.filtered_ann_reason != FILTERED_ANN_REASON:
            raise ValueError("Filtered ANN support must be explicitly unsupported with its reason")
        if [r.name for r in self.regimes] != REGIME_NAMES:
            raise ValueError("Study needs the baseline, clustered, and skewed regimes in order")
        cohort = self.plan.orders()[0]
        for regime in self.regimes:
            for cell in regime.cells:
                if cell.k != K or [lookup.probe for lookup in cell.lookups] != (cohort if cell.lookups else []):
                    raise ValueError("Cells must share the plan's probes and k")
        if len({r.rows for r in self.regimes}) != 1:
            raise ValueError("Regimes must share the corpus size")
        for edge in self.edges.cases:
            if [lookup.probe for lookup in edge.lookups] != list(range(1, EDGE_PROBES + 1)):
                raise ValueError("Edge cases must cover the edge probes")
        return self

    def require_match(self, other: Self) -> None:
        if self.model_dump(exclude={"regimes", "edges"}) != other.model_dump(exclude={"regimes", "edges"}):
            raise ValueError("Study workloads or environments differ")
        for mine, theirs in zip(self.regimes, other.regimes, strict=True):
            mine.require_match(theirs)
        if self.edges.model_dump(exclude={"cases": {"__all__": {"lookups"}}}) != other.edges.model_dump(
            exclude={"cases": {"__all__": {"lookups"}}}
        ):
            raise ValueError("Edge corpora differ")

    def summary(self) -> dict[str, Any]:
        return {
            "filtered_ann": self.filtered_ann,
            "regimes": {
                regime.name: {
                    "rows": regime.rows,
                    "neighbor_category_agreement": regime.stats.neighbor_category_agreement,
                    "chance_category_agreement": regime.stats.chance_category_agreement,
                    "top_category_share": regime.stats.top_share,
                    "cells": [
                        {
                            "kind": cell.kind,
                            "level": cell.level,
                            "requested_fraction": cell.requested_fraction,
                            "actual_fraction": cell.actual_fraction,
                            "actual_count": cell.actual_count,
                            "mean_returned": fmean(len(x.ids) for x in cell.lookups) if cell.lookups else None,
                            "tied_cutoffs": sum(x.tied_cutoff for x in cell.lookups),
                        }
                        for cell in regime.cells
                    ],
                }
                for regime in self.regimes
            },
            "edges": {case.name: {"eligible": case.eligible, "k": case.k} for case in self.edges.cases},
        }

    def verify_identity(self) -> None:
        plan_seed = self.plan.seed
        for regime in self.regimes:
            if regime.geometry is None:
                continue
            corpus, observation = generate(regime.geometry, plan_seed, regime.name)
            if (
                corpus.digest() != regime.content_digest
                or generated_identity(regime.geometry, plan_seed, regime.name) != regime.data_identity
                or observation != regime.observation
            ):
                raise ValueError(f"Regime {regime.name} no longer matches its generator")
        if edge_corpus(plan_seed).digest() != self.edges.content_digest:
            raise ValueError("Edge corpus no longer matches its generator")


def require_plan(plan: Plan) -> None:
    if plan.dimensions != DIMENSIONS or plan.scale != SCALE or plan.passes != 1:
        raise ValueError("Filter study requires scale 0.001, 64 dimensions, and one pass")


@dataclass(frozen=True, slots=True)
class Corpus:
    vectors: list[tuple[int, list[float], str]]
    probes: dict[int, list[float]]

    def digest(self) -> str:
        hasher = sha256()
        for key, embedding, category in self.vectors:
            hasher.update(struct.pack(f"<q{len(embedding)}f", key, *embedding))
            hasher.update(category.encode() + b"\0")
        for key in sorted(self.probes):
            hasher.update(struct.pack(f"<q{len(self.probes[key])}f", key, *self.probes[key]))
        return hasher.hexdigest()


def unit(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(math.fsum(x * x for x in vector))
    return [x / norm for x in vector]


def float32(vector: Sequence[float]) -> list[float]:
    return list(struct.unpack(f"<{len(vector)}f", struct.pack(f"<{len(vector)}f", *vector)))


def zipf(count: int, skew: float) -> list[float]:
    return [1 / (rank + 1) ** skew for rank in range(count)]


def category_name(index: int) -> str:
    return f"category_{index + 1:02d}"


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


def generated_identity(geometry: Geometry, seed: int, name: str) -> str:
    return sha256(f"{name}:{seed}:{geometry.model_dump_json()}".encode()).hexdigest()


def generate(geometry: Geometry, seed: int, name: str) -> tuple[Corpus, Observation]:
    rng = random.Random(f"{seed}:{name}")
    width = geometry.dimensions
    centers = [unit([rng.gauss(0, 1) for _ in range(width)]) for _ in range(geometry.clusters)]
    cluster_weights = zipf(geometry.clusters, geometry.skew)
    category_weights = zipf(geometry.categories, geometry.skew)

    def draw(cluster: int) -> list[float]:
        noise = [rng.gauss(0, 1) / math.sqrt(width) for _ in range(width)]
        return float32(unit([geometry.separation * c + n for c, n in zip(centers[cluster], noise, strict=True)]))

    vectors: list[tuple[int, list[float], str]] = []
    clusters: list[int] = []
    agreeing = 0
    for key in range(1, geometry.rows + 1):
        cluster = rng.choices(range(geometry.clusters), cluster_weights)[0]
        own = cluster % geometry.categories
        category = (
            own if rng.random() < geometry.correlation else rng.choices(range(geometry.categories), category_weights)[0]
        )
        agreeing += category == own
        clusters.append(cluster)
        vectors.append((key, draw(cluster), category_name(category)))
    probes = {
        key: draw(rng.choices(range(geometry.clusters), cluster_weights)[0]) for key in range(1, NUM_QUERY_VECTORS + 1)
    }
    pairs = [cosine(a, b) for i, a in enumerate(centers) for b in centers[i + 1 :]]
    counts = Counter(clusters)
    observation = Observation(
        cluster_sizes=[counts[i] for i in range(geometry.clusters)],
        center_cosine_mean=fmean(pairs),
        center_cosine_max=max(pairs),
        within_cosine_mean=fmean(
            cosine(vector, centers[c]) for (_, vector, _), c in zip(vectors, clusters, strict=True)
        ),
        category_agreement=agreeing / geometry.rows,
    )
    return Corpus(vectors, probes), observation


def edge_corpus(seed: int) -> Corpus:
    rng = random.Random(f"{seed}:edges")

    def draw() -> list[float]:
        return float32(unit([rng.gauss(0, 1) for _ in range(DIMENSIONS)]))

    tied = draw()
    vectors: list[tuple[int, list[float], str]] = []
    for category, count in EDGE_ROWS.items():
        for _ in range(count):
            vectors.append((len(vectors) + 1, tied if category == "category_tie" else draw(), category))
    return Corpus(vectors, {key: draw() for key in range(1, EDGE_PROBES + 1)})


def load_corpus(conn: duckdb.DuckDBPyConnection, corpus: Corpus) -> None:
    conn.execute(get_all_create_table_sql("duckdb", DIMENSIONS))
    conn.execute(
        "INSERT INTO vectors SELECT id, embedding, category, 'doc_' || id FROM "
        "(SELECT unnest(?) AS id, unnest(?) AS embedding, unnest(?) AS category)",
        tuple(zip(*corpus.vectors, strict=True)),
    )
    conn.execute(
        "INSERT INTO vector_queries SELECT unnest(?), unnest(?)",
        (list(corpus.probes), list(corpus.probes.values())),
    )


def read_corpus(conn: duckdb.DuckDBPyConnection) -> Corpus:
    vectors = [
        (int(k), list(e), c)
        for k, e, c in conn.execute("SELECT id, embedding, category FROM vectors ORDER BY id").fetchall()
    ]
    probes = {
        int(k): list(v)
        for k, v in conn.execute("SELECT query_id, query_vector FROM vector_queries ORDER BY query_id").fetchall()
    }
    if not vectors or sorted(probes) != list(range(1, len(probes) + 1)):
        raise ValueError("Expected vectors and consecutive query IDs from 1")
    return Corpus(vectors, probes)


def require_digest(conn: duckdb.DuckDBPyConnection, expected: str) -> None:
    if read_corpus(conn).digest() != expected:
        raise ValueError("Corpus changed during the study")


def predicate(categories: Sequence[str]) -> str:
    return "" if not categories else " WHERE v.category IN (" + ", ".join(f"'{name}'" for name in categories) + ")"


def run_lookup(
    conn: duckdb.DuckDBPyConnection, corpus: Corpus, selection: Filter, probe: int, k: int, view: str | None = None
) -> tuple[Lookup, ExactNeighbors]:
    query = VectorQuery("FILTER_STUDY", "cosine", probe, k, tuple(selection.categories))
    prefix, filtered = "", query
    if view is not None:
        prefix = f"WITH vectors AS (SELECT * FROM {view}) "
        filtered = VectorQuery("FILTER_STUDY", "cosine", probe, k, (view,))
    sql = prefix + _CANONICAL.render(filtered)
    verify_exact_scan(conn, sql)
    rows = conn.execute(sql).fetchall()
    neighbors = exact_neighbors(query, corpus.vectors, corpus.probes[probe])
    neighbors.verify(rows)
    eligible = conn.execute(prefix + "SELECT count(*) FROM vectors v" + predicate(filtered.categories)).fetchone()[0]
    if eligible != len(neighbors.scores):
        raise ValueError("SQL and oracle disagree on the eligible rows")
    ambiguous = len(neighbors.ordered) > k
    if ambiguous:
        try:
            neighbors.unambiguous_ids()
            ambiguous = False
        except ValueError:
            pass
    lookup = Lookup(
        probe=probe,
        ids=[int(row[0]) for row in rows],
        scores=[float(row[1]) for row in rows],
        eligible=eligible,
        tied_cutoff=ambiguous,
    )
    return lookup, neighbors


@dataclass(frozen=True, slots=True)
class Selection:
    kind: Literal["unfiltered", "multi", "collapsed"]
    level: LevelName | None
    categories: list[str]
    count: int


def reachable_counts(counts: dict[str, int]) -> dict[int, list[str]]:
    combined: dict[int, list[str]] = {}
    earlier: list[tuple[str, int]] = []
    for name in sorted(counts):
        size = counts[name]
        added = {total + size: [*names, name] for total, names in combined.items()}
        for other, other_size in earlier:
            added.setdefault(other_size + size, [other, name])
        for total, names in added.items():
            combined.setdefault(total, names)
        earlier.append((name, size))
    return {total: names for total, names in combined.items() if total < sum(counts.values())}


def plan_selections(counts: dict[str, int], rows: int) -> list[Selection]:
    selections = [Selection("unfiltered", None, [], rows)]
    reachable = reachable_counts(counts)
    for level, target in LEVELS:
        if not reachable:
            raise ValueError("Multi-category filters need at least three categories")
        best = min(reachable, key=lambda total: (abs(total / rows - target), total))
        if abs(best / rows - target) > RELATIVE_SELECTIVITY_TOLERANCE * target:
            raise ValueError(f"No multi-category filter reaches the {level} selectivity within tolerance")
        selections.append(Selection("multi", level, reachable[best], best))
        selections.append(Selection("collapsed", level, reachable[best], best))
    return selections


def corpus_stats(corpus: Corpus, neighbors: list[ExactNeighbors]) -> CorpusStats:
    rows = len(corpus.vectors)
    counts = Counter(category for _, _, category in corpus.vectors)
    category_of = {key: category for key, _, category in corpus.vectors}
    shares = [n / rows for n in counts.values()]
    distances = [1 - score for found in neighbors for score in found.scores.values()]
    shared = [
        max(Counter(category_of[key] for key in found.ordered[:K]).values()) / min(K, len(found.ordered))
        for found in neighbors
    ]
    norms = [math.hypot(*embedding) for _, embedding, _ in corpus.vectors] + [
        math.hypot(*v) for v in corpus.probes.values()
    ]
    return CorpusStats(
        rows=rows,
        categories=dict(sorted(counts.items())),
        top_share=max(shares),
        effective_categories=math.exp(-math.fsum(s * math.log(s) for s in shares)),
        norm_min=min(norms),
        norm_max=max(norms),
        distance_mean=fmean(distances),
        distance_stdev=pstdev(distances),
        distance_min=min(distances),
        distance_max=max(distances),
        nearest_distance_mean=fmean(1 - found.scores[found.ordered[0]] for found in neighbors),
        kth_distance_mean=fmean(1 - found.scores[found.ordered[K - 1]] for found in neighbors),
        neighbor_category_agreement=fmean(shared),
        chance_category_agreement=math.fsum(s * s for s in shares),
    )


def measure_regime(
    conn: duckdb.DuckDBPyConnection,
    name: str,
    data_identity: str,
    cohort: list[int],
    geometry: Geometry | None = None,
    observation: Observation | None = None,
    expected_digest: str | None = None,
) -> RegimeRun:
    corpus = read_corpus(conn)
    digest = corpus.digest()
    if len(corpus.probes) != NUM_QUERY_VECTORS:
        raise ValueError("Expected each generated query ID exactly once")
    if expected_digest is not None and digest != expected_digest:
        raise ValueError("Loaded corpus differs from the generated corpus")
    rows = len(corpus.vectors)
    counts = Counter(category for _, _, category in corpus.vectors)
    selections = plan_selections(dict(counts), rows)
    lookups: dict[int, list[Lookup]] = {i: [] for i in range(len(selections))}
    unfiltered: list[ExactNeighbors] = []
    for selection in selections:
        if selection.kind == "collapsed":
            members = ", ".join(f"'{name}'" for name in selection.categories)
            conn.execute(
                f"CREATE TEMP VIEW coarse_{selection.level} AS SELECT id, embedding, "
                f"CASE WHEN category IN ({members}) THEN 'coarse_{selection.level}' ELSE category END AS category "
                "FROM vectors"
            )
    for probe in cohort:
        for index, selection in enumerate(selections):
            view = f"coarse_{selection.level}" if selection.kind == "collapsed" else None
            lookup, neighbors = run_lookup(conn, corpus, Filter(categories=selection.categories), probe, K, view)
            lookups[index].append(lookup)
            if not index:
                unfiltered.append(neighbors)
    stats = corpus_stats(corpus, unfiltered)
    require_digest(conn, digest)
    cells = []
    for index, selection in enumerate(selections):
        target = TARGETS.get(selection.level) if selection.level else None
        tolerance = RELATIVE_SELECTIVITY_TOLERANCE * target if target else None
        cells.append(
            Cell(
                kind=selection.kind,
                level=selection.level,
                filter=Filter(categories=selection.categories),
                k=K,
                requested_fraction=target,
                requested_count=None if target is None else round(target * rows),
                tolerance=tolerance,
                actual_count=selection.count,
                actual_fraction=selection.count / rows,
                lookups=lookups[index],
            )
        )
    return RegimeRun(
        name=name,
        data_identity=data_identity,
        content_digest=digest,
        rows=rows,
        dimensions=DIMENSIONS,
        geometry=geometry,
        observation=observation,
        stats=stats,
        cells=cells,
    )


def measure_edges(seed: int) -> EdgeRun:
    corpus = edge_corpus(seed)
    with duckdb.connect(config={"threads": 1}) as conn:
        load_corpus(conn, corpus)
        digest = corpus.digest()
        require_digest(conn, digest)
        cases = []
        for name, categories, k in EDGE_CASES:
            selection = Filter(categories=categories)
            results = [run_lookup(conn, corpus, selection, probe, k)[0] for probe in range(1, EDGE_PROBES + 1)]
            cases.append(EdgeCase(name=name, filter=selection, k=k, eligible=results[0].eligible, lookups=results))
        require_digest(conn, digest)
    return EdgeRun(
        data_identity=sha256(f"edges:{seed}".encode()).hexdigest(),
        content_digest=digest,
        rows=len(corpus.vectors),
        cases=cases,
        invalid_filters=[
            Rejection(label=label, categories=categories) for label, categories in INVALID_FILTERS.items()
        ],
    )


def run_study(plan: Plan, baseline: Callable[[duckdb.DuckDBPyConnection], str]) -> Study:
    require_plan(plan)
    cohort = plan.orders()[0]
    with duckdb.connect(config={"threads": 1}) as conn:
        identity = baseline(conn)
        regimes = [measure_regime(conn, "baseline", identity, cohort)]
    for name, preset in PRESETS.items():
        geometry = Geometry(rows=regimes[0].rows, dimensions=DIMENSIONS, **preset)
        corpus, observation = generate(geometry, plan.seed, name)
        with duckdb.connect(config={"threads": 1}) as conn:
            load_corpus(conn, corpus)
            regimes.append(
                measure_regime(
                    conn,
                    name,
                    generated_identity(geometry, plan.seed, name),
                    cohort,
                    geometry,
                    observation,
                    corpus.digest(),
                )
            )
    return Study(
        kind="vector-filter-v1",
        plan=plan,
        protocol="exact-oracle-filtered-cosine-one-connection-per-regime",
        filtered_ann="unsupported",
        filtered_ann_reason=FILTERED_ANN_REASON,
        benchbox_version=version("benchbox"),
        duckdb_version=duckdb.__version__,
        datagen_version=version("benchbox-datagen"),
        regimes=regimes,
        edges=measure_edges(plan.seed),
    )


def load_study(text: str | bytes) -> Study:
    study = Study.model_validate_json(text)
    study.verify_identity()
    return study


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare filtered exact cosine retrieval across corpus distributions")
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--probes", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    from examples.use_cases.vector_study_inputs import synthetic

    study = run_study(Plan(probes=args.probes, passes=1, seed=args.seed, dimensions=DIMENSIONS, scale=SCALE), synthetic)
    text = study.model_dump_json(indent=2)
    load_study(text)
    with args.output.open("x", encoding="utf-8") as output:
        output.write(text)
    load_study(args.output.read_bytes())
    if args.baseline:
        previous = load_study(args.baseline.read_bytes())
        previous.require_match(study)
        print("Baseline:", json.dumps(previous.summary(), indent=2))
    print(json.dumps(study.summary(), indent=2))


if __name__ == "__main__":
    main()
