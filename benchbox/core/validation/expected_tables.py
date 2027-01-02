from __future__ import annotations

import re
from contextlib import suppress
from pathlib import Path
from typing import Any

from benchbox.utils.datagen_backend import backend_omits_dbgen_version, resolve_bound_backend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, read_source_generator

_CREATE_TABLE_RE = re.compile(
    r'\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:["`]?\w+["`]?\.)*["`]?(\w+)', re.IGNORECASE
)


def _declared_table_names(benchmark: Any) -> list[str] | None:
    try:
        if hasattr(benchmark, "get_schema") and callable(benchmark.get_schema):
            schema = benchmark.get_schema()
            if isinstance(schema, list) and schema and isinstance(schema[0], dict) and "name" in schema[0]:
                return [str(t["name"]).lower() for t in schema]
            if isinstance(schema, list) and schema and not isinstance(schema[0], dict):
                return [str(t).lower() for t in schema]
            if isinstance(schema, dict):
                return [str(t).lower() for t in schema]
    except Exception:
        pass
    try:
        if hasattr(benchmark, "get_available_tables") and callable(benchmark.get_available_tables):
            return [str(t).lower() for t in benchmark.get_available_tables()]
        if hasattr(benchmark, "get_table_names") and callable(benchmark.get_table_names):
            return [str(t).lower() for t in benchmark.get_table_names()]
    except Exception:
        pass
    if hasattr(benchmark, "tables") and benchmark.tables and hasattr(benchmark.tables, "keys"):
        try:
            return [str(t).lower() for t in benchmark.tables.keys()]
        except (TypeError, AttributeError):
            pass
    return None


def created_table_names(benchmark: Any) -> set[str]:
    names = set(_declared_table_names(benchmark) or ())
    for source in ("get_schema", "get_create_tables_sql"):
        with suppress(Exception):
            sql = getattr(benchmark, source)()
            if isinstance(sql, str):
                names.update(name.lower() for name in _CREATE_TABLE_RE.findall(sql))
    return names


def _data_generator_backend(benchmark: Any) -> str | None:
    output_dir = getattr(benchmark, "output_dir", None)
    if output_dir is not None and (Path(str(output_dir)) / MANIFEST_FILENAME).is_file():
        return read_source_generator(output_dir)[0] or "legacy"
    return resolve_bound_backend(benchmark).name


def ungenerated_table_names(benchmark: Any) -> frozenset[str]:
    omitted = backend_omits_dbgen_version(_data_generator_backend(benchmark))
    return frozenset({"dbgen_version"}) if omitted else frozenset()


def expected_table_names(benchmark: Any) -> list[str] | None:
    names = _declared_table_names(benchmark)
    if names is None:
        return None
    ungenerated = ungenerated_table_names(benchmark)
    return [name for name in names if name not in ungenerated]
