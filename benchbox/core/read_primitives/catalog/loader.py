from __future__ import annotations

from dataclasses import dataclass
from importlib import resources as _resources

from benchbox.core.primitives.catalog.loader import ResultContract, load_query_catalog
from benchbox.core.read_primitives.sampling_sql import SAMPLING_QUERIES
from benchbox.core.read_primitives.simplification import PROBES

CATALOG_FILENAME = "queries.yaml"
resources = _resources


class PrimitivesCatalogError(RuntimeError):
    pass


@dataclass(frozen=True)
class PrimitiveQuery:
    id: str
    category: str
    sql: str
    description: str | None = None
    variants: dict[str, str] | None = None
    skip_on: list[str] | None = None
    result_contract: ResultContract | None = None


@dataclass(frozen=True)
class PrimitiveCatalog:
    version: int
    queries: dict[str, PrimitiveQuery]


def load_primitives_catalog() -> PrimitiveCatalog:
    catalog = load_query_catalog(
        package=__package__,
        catalog_filename=CATALOG_FILENAME,
        error_class=PrimitivesCatalogError,
        label="Read Primitives",
        build_query=PrimitiveQuery,
        build_catalog=PrimitiveCatalog,
    )
    if catalog.version >= 2:
        for probe in PROBES:
            if probe.query_id in catalog.queries:
                raise PrimitivesCatalogError(f"Duplicate query id: {probe.query_id}")
            skip_on = ["clickhouse"] if probe.query_id == "optimizer_simplify_null_not_in" else None
            catalog.queries[probe.query_id] = PrimitiveQuery(probe.query_id, "optimizer", probe.sql, skip_on=skip_on)
    if catalog.version >= 3:
        for query_id, sql in SAMPLING_QUERIES.items():
            if query_id in catalog.queries:
                raise PrimitivesCatalogError(f"Duplicate query id: {query_id}")
            catalog.queries[query_id] = PrimitiveQuery(query_id, "sampling", sql)
    return catalog


__all__ = [
    "PrimitiveCatalog",
    "PrimitiveQuery",
    "PrimitivesCatalogError",
    "ResultContract",
    "load_primitives_catalog",
    "resources",
]
