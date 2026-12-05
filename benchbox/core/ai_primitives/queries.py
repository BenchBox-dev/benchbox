# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from benchbox.core.ai_primitives.catalog import AIQuery, load_ai_catalog
from benchbox.core.primitives_utils import get_entry_by_id
from benchbox.core.query_catalog_base import BaseQueryCatalogMixin


class AIQueryManager(BaseQueryCatalogMixin):
    def __init__(self) -> None:
        catalog = load_ai_catalog()
        self._catalog_version = catalog.version
        self._entries = catalog.queries
        self._queries: dict[str, str] = {query_id: entry.sql for query_id, entry in catalog.queries.items()}
        self._category_index = self._build_category_index(catalog.queries)

    @property
    def catalog_version(self) -> int:
        return self._catalog_version

    def get_query_entry(self, query_id: str) -> AIQuery:
        return get_entry_by_id(self._entries, query_id, "query")

    def get_supported_queries(self, dialect: str) -> dict[str, str]:
        supported = {}
        for query_id, entry in self._entries.items():
            if entry.skip_on and dialect.lower() in entry.skip_on:
                continue
            if entry.variants and dialect.lower() in entry.variants:
                supported[query_id] = entry.variants[dialect.lower()]
            else:
                supported[query_id] = entry.sql
        return supported

    def get_query_cost_estimate(self, query_id: str, num_rows: int = 1) -> float:
        entry = self.get_query_entry(query_id)
        estimated_tokens = entry.estimated_tokens * num_rows
        return (estimated_tokens / 1000) * entry.cost_per_1k_tokens


__all__ = ["AIQueryManager"]
