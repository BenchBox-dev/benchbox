from __future__ import annotations

from benchbox.core.query_catalog_base import BaseQueryCatalogMixin, QuerySkippedError
from benchbox.core.read_primitives.catalog import load_primitives_catalog
from benchbox.core.read_primitives.sampling_sql import SAMPLING_QUERIES, translate_sampling_query
from benchbox.utils.dialect_utils import UnknownSqlDialectError, resolve_sql_dialect

DECIMAL_ARITHMETIC = "decimal_arithmetic"


class ReadPrimitivesQueryManager(BaseQueryCatalogMixin):
    def __init__(self) -> None:
        catalog = load_primitives_catalog()
        self._catalog_version = catalog.version
        self._entries = catalog.queries
        self._queries: dict[str, str] = {query_id: entry.sql for query_id, entry in catalog.queries.items()}
        self._category_index = self._build_category_index(catalog.queries)

    @property
    def catalog_version(self) -> int:

        return self._catalog_version

    def get_query(self, query_id: str, dialect: str | None = None) -> str:
        if dialect and query_id in SAMPLING_QUERIES:
            return translate_sampling_query(query_id, dialect)
        if dialect and query_id == DECIMAL_ARITHMETIC:
            if not self.skips_exact_decimal(dialect):
                try:
                    native = resolve_sql_dialect(dialect)
                except UnknownSqlDialectError:
                    native = None
                if native and self.has_variant(query_id, native):
                    return super().get_query(query_id, native)
            raise QuerySkippedError(
                f"Query '{query_id}' is not supported on dialect '{dialect}': no exact DECIMAL(38,23) quotient"
            )
        return super().get_query(query_id, dialect)

    def skips_exact_decimal(self, platform: str) -> bool:
        name = platform.strip().lower().replace("_", "-")
        return name in (self._entries[DECIMAL_ARITHMETIC].skip_on or ())

    def get_query_category(self, query_id: str) -> str:
        try:
            entry = self._entries[query_id]
            return entry.category.lower()
        except KeyError as exc:
            raise ValueError(f"Invalid query ID: {query_id}") from exc


__all__ = ["ReadPrimitivesQueryManager"]
