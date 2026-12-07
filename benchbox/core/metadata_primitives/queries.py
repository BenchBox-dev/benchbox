# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from benchbox.core.metadata_primitives.catalog import MetadataQuery, load_metadata_catalog
from benchbox.core.primitives_utils import get_entry_by_id
from benchbox.core.query_catalog_base import BaseQueryCatalogMixin


class MetadataPrimitivesQueryManager(BaseQueryCatalogMixin):
    def __init__(self) -> None:
        catalog = load_metadata_catalog()
        self._catalog_version = catalog.version
        self._entries = catalog.queries
        self._queries: dict[str, str] = {query_id: entry.sql for query_id, entry in catalog.queries.items()}
        self._category_index = self._build_category_index(catalog.queries)

    @property
    def catalog_version(self) -> int:
        return self._catalog_version

    def get_query_entry(self, query_id: str) -> MetadataQuery:
        return get_entry_by_id(self._entries, query_id, "query")

    def get_queries_for_dialect(self, dialect: str) -> dict[str, str]:
        normalized_dialect = dialect.lower().strip()
        result = {}

        for query_id, entry in self._entries.items():
            if entry.skip_on and normalized_dialect in entry.skip_on:
                continue

            if entry.variants and normalized_dialect in entry.variants:
                result[query_id] = entry.variants[normalized_dialect]
            else:
                result[query_id] = entry.sql

        return result


__all__ = ["MetadataPrimitivesQueryManager"]
