from __future__ import annotations

import warnings
from pathlib import Path
from typing import Optional, Union

MULTI_PART_QUERY_IDS = frozenset({14, 23, 24, 39})
KNOWN_DIALECTS = frozenset({"ansi", "netezza", "oracle", "db2", "sqlserver"})


class TPCDSError(Exception):
    pass


class QueryTemplateCatalog:
    def __init__(self, templates_dir: Path) -> None:
        self.templates_dir = templates_dir
        self._supported_dialects = self._detect_supported_dialects()

    def _detect_supported_dialects(self) -> set[str]:
        dialects = {path.stem for path in self.templates_dir.glob("*.tpl") if path.stem in KNOWN_DIALECTS}
        dialects.add("ansi")
        return dialects

    def _validate_dialect(self, dialect: str) -> str:
        dialect_lower = dialect.lower()

        if dialect_lower not in self._supported_dialects:
            warnings.warn(f"Dialect '{dialect}' not supported, falling back to 'netezza'", stacklevel=2)
            return "netezza"

        return dialect_lower

    def get_supported_dialects(self) -> set[str]:
        return self._supported_dialects.copy()

    def _parse_query_id(self, query_id: Union[int, str]) -> tuple[int, Optional[str]]:
        if isinstance(query_id, int):
            return query_id, None

        query_str = str(query_id).strip().lower()

        if query_str[-1] in ("a", "b"):
            try:
                base_id = int(query_str[:-1])
                variant = query_str[-1]
                return base_id, variant
            except ValueError:
                pass

        try:
            return int(query_str), None
        except ValueError:
            raise ValueError(f"Invalid query ID format: {query_id}. Expected int or string like '14a'") from None

    def _checked_query_id(self, query_id: Union[int, str]) -> tuple[int, Optional[str]]:
        try:
            base_query_id, variant = self._parse_query_id(query_id)
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid query_id: {e}") from e

        if not (1 <= base_query_id <= 99):
            raise ValueError(f"Query ID must be 1-99, got {base_query_id}")
        return base_query_id, variant

    def _select_multi_part(self, sql_query: str, query_id: int, variant: Optional[str]) -> str:
        parts = [p.strip() for p in sql_query.split(";") if p.strip()]
        if len(parts) < 2:
            raise TPCDSError(f"Expected 2 queries for multi-part query {query_id}, but found {len(parts)}")

        part_index = 0 if variant == "a" else 1
        if part_index >= len(parts):
            raise TPCDSError(f"Query {query_id}{variant} not found - only {len(parts)} parts available")
        return parts[part_index]

    def get_available_queries(self) -> list[str]:
        queries = []
        for template_file in sorted(self.templates_dir.glob("query*.tpl")):
            query_name = template_file.stem
            if query_name.startswith("query"):
                query_id = query_name[5:]
                if query_id.isdigit() or (len(query_id) > 1 and query_id[:-1].isdigit() and query_id[-1] in "ab"):
                    queries.append(query_id)
        return queries

    def get_query_variations(self, query_id: int) -> list[str]:
        variations = [str(query_id)]

        variants_dir = self.templates_dir.parent / "query_variants"
        if variants_dir.exists():
            for variant_suffix in ["a", "b", "c", "d"]:
                variant_file = variants_dir / f"query{query_id}{variant_suffix}.tpl"
                if variant_file.exists():
                    variations.append(f"{query_id}{variant_suffix}")

        return variations

    def validate_query_id(self, query_id: Union[int, str]) -> bool:
        try:
            base_query_id, variant = self._parse_query_id(query_id)
            if not (1 <= base_query_id <= 99):
                return False

            query_template = self.templates_dir / f"query{base_query_id}.tpl"
            if not query_template.exists():
                return False

            if variant:
                variants_dir = self.templates_dir.parent / "query_variants"
                variant_template = variants_dir / f"query{base_query_id}{variant}.tpl"
                if not variant_template.exists():
                    return False

            return True
        except (ValueError, TypeError):
            return False

    def clear_cache(self) -> None:
        return None
