from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from contextlib import contextmanager
from functools import cache
from typing import Any, NamedTuple

from benchbox.core.results.message_secrets import redact_quoted_secrets
from benchbox.core.results.platform_options import scrub_uri_credentials
from benchbox.platforms.base.dataset_upload import UploadTarget, is_upload_location, read_manifest

logger = logging.getLogger(__name__)

_CAUSE_LIMIT = 300

TABLE = "table"
VIEW = "view"
EXTERNAL_TABLE = "external table"


def duckdb_identifier_matches(column: str, expression: str) -> str:
    alphabet = "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'"
    return f"translate({column}, {alphabet}) = translate({expression}, {alphabet})"


DUCKDB_CURRENT_CATALOG = duckdb_identifier_matches("database_name", "current_database()")
DUCKDB_CURRENT_SCHEMA = duckdb_identifier_matches("schema_name", "current_schema()")
DUCKDB_CURRENT_NAMESPACE = f"{DUCKDB_CURRENT_CATALOG} AND {DUCKDB_CURRENT_SCHEMA}"
DUCKDB_TABLE_CATALOG = duckdb_identifier_matches("table_catalog", "current_database()")
DUCKDB_TABLE_SCHEMA = duckdb_identifier_matches("table_schema", "current_schema()")
DUCKDB_VIEWS_SQL = f"SELECT lower(view_name), sql FROM duckdb_views() WHERE NOT internal AND {DUCKDB_CURRENT_NAMESPACE}"
DUCKDB_RELATION_KINDS_SQL = (
    "SELECT lower(table_name), table_type FROM information_schema.tables "
    f"WHERE {DUCKDB_TABLE_CATALOG} AND {DUCKDB_TABLE_SCHEMA}"
)
_IDENTIFIER = r'(?:"(?:[^"]|"")*"|\w+)'
_VIEW_BODY = re.compile(rf"CREATE VIEW (?:{_IDENTIFIER}\.)*{_IDENTIFIER} AS (.*?);?\s*", re.DOTALL)
_DUCKLAKE_CATALOG = re.compile(r"benchbox_lake_[0-9a-f]{12}")
_PLAIN_SELECT_KEYS = frozenset({"type", "select_list", "from_table", "aggregate_handling"})
_SCANS = frozenset({"read_parquet", "read_csv", "read_vortex", "delta_scan", "iceberg_scan"})
_CSV_OPTIONS = frozenset({"delim", "header", "ignore_errors", "nullstr"})


def _pruned(node: Any) -> Any:
    if isinstance(node, dict):
        pruned = {key: _pruned(value) for key, value in node.items() if not key.startswith("query_location")}
        return {key: value for key, value in pruned.items() if value not in (None, "", [], {})}
    if isinstance(node, list):
        return [_pruned(item) for item in node]
    return node


def _benchbox_options(function: str, options: set[str]) -> bool:
    if function == "read_parquet":
        return options in ({"hive_partitioning"}, {"hive_partitioning", "hive_types"})
    if function == "read_csv":
        rest = options - _CSV_OPTIONS - {"hive_partitioning", "compression"}
        return options >= _CSV_OPTIONS and rest in ({"auto_detect"}, {"names", "null_padding"})
    return not options


def _arguments(function: dict[str, Any]) -> list[dict[str, Any]]:
    if "children" in function:
        return function["children"]
    arguments = function.get("arguments", [])
    if any(set(argument) != {"expression"} for argument in arguments):
        return []
    return [argument["expression"] for argument in arguments]


def _is_file_scan(table: dict[str, Any], exact: bool) -> bool:
    if table["type"] != "TABLE_FUNCTION" or set(table) - {"type", "function", "with_ordinality"}:
        return False
    function = table["function"]["function_name"]
    arguments = _arguments(table["function"])
    if function not in _SCANS or not arguments:
        return False
    source, *options = arguments
    paths = _arguments(source) if source.get("function_name") == "list_value" else [source]
    if not paths or any(path["class"] != "CONSTANT" for path in paths):
        return False
    if any(option.get("type") != "COMPARE_EQUAL" for option in options):
        return False
    return not exact or _benchbox_options(function, {option["left"]["column_names"][0] for option in options})


def _is_file_query(node: dict[str, Any], exact: bool, *, projected: bool) -> bool:
    if node["type"] == "SET_OPERATION_NODE":
        children = [*node.get("children", []), *(node[side] for side in ("left", "right") if side in node)]
        return (
            node["setop_type"] == "UNION"
            and node.get("setop_all") is True
            and not node.get("modifiers")
            and all(_is_file_query(child, exact, projected=projected) for child in children)
        )
    if set(node) - _PLAIN_SELECT_KEYS or node.get("aggregate_handling") != "STANDARD_HANDLING":
        return False
    select = node["select_list"]
    star = len(select) == 1 and {key for key, value in select[0].items() if value is not False} == {"class", "type"}
    star = star and select[0]["type"] == "STAR"
    columns = all(set(item) == {"class", "type", "column_names"} and item["class"] == "COLUMN_REF" for item in select)
    if not (star or (projected and columns)):
        return False
    table = node["from_table"]
    if table["type"] == "SUBQUERY" and set(table) == {"type", "subquery"}:
        return _is_file_query(table["subquery"]["node"], exact, projected=True)
    return _is_file_scan(table, exact)


def _is_benchbox_view(parser: Any, name: str, sql: str, marked: bool) -> bool:
    try:
        return _matches_benchbox_form(parser, name, sql, marked)
    except Exception:
        return False


def _matches_benchbox_form(parser: Any, name: str, sql: str, marked: bool) -> bool:
    body = _VIEW_BODY.fullmatch(sql)
    if body is None:
        return False
    parsed = json.loads(parser.execute("SELECT json_serialize_sql(?)", [body[1]]).fetchone()[0])
    if parsed["error"] or len(parsed["statements"]) != 1:
        return False
    node = _pruned(parsed["statements"][0]["node"])
    table = node.get("from_table", {})
    if (
        table.get("type") == "BASE_TABLE"
        and set(node) <= _PLAIN_SELECT_KEYS
        and [item["type"] for item in node["select_list"]] == ["STAR"]
    ):
        return bool(_DUCKLAKE_CATALOG.fullmatch(table.get("catalog_name", ""))) and table["table_name"].lower() == name
    return _is_file_query(node, exact=not marked, projected=False)


def named_relation_kinds(rows: Iterable[tuple[str, str]], names: set[str]) -> dict[str, str]:
    return {name: VIEW if table_type == "VIEW" else TABLE for name, table_type in rows if name in names}


def duckdb_relation_kinds(connection: Any, names: set[str]) -> dict[str, str]:
    return named_relation_kinds(connection.execute(DUCKDB_RELATION_KINDS_SQL).fetchall(), names)


_QUOTED = r"""'(?:[^'\\]|\\.|'')*'|"(?:[^"]|"")*"|`[^`]*`"""


def ddl_clauses(pattern: str, ddl: str) -> dict[str, tuple[str, int]]:
    found: dict[str, tuple[str, int]] = {}
    for match in re.finditer(rf"(?P<clause>{pattern})|{_QUOTED}", ddl, re.IGNORECASE):
        if match["clause"] is None:
            continue
        for name, value in match.groupdict().items():
            if value is not None and name != "clause":
                found.setdefault(name, (value, match.start()))
    return found


CREATE = "create"
KEEP = "keep"
REPLACE = "replace"
REFUSE = "refuse"

_TYPE_ALIASES = {
    "int": "integer",
    "int4": "integer",
    "int8": "bigint",
    "int2": "smallint",
    "string": "varchar",
    "text": "varchar",
    "character varying": "varchar",
    "character": "char",
    "bpchar": "char",
    "numeric": "decimal",
    "float8": "double",
    "double precision": "double",
    "float4": "real",
    "bool": "boolean",
    "bit": "boolean",
    "datetime": "timestamp",
    "datetime2": "timestamp",
    "timestamp without time zone": "timestamp",
    "timestamp_ntz": "timestamp",
}


def comparable_type(column_type: str) -> str:
    text = " ".join(str(column_type).lower().split())
    base, _, parameters = text.partition("(")
    base = _TYPE_ALIASES.get(base.strip(), base.strip())
    if base not in ("varchar", "char", "decimal") or not parameters:
        return base
    return f"{base}({re.sub(r'[^0-9,]', '', parameters)})"


class ExternalDefinition(NamedTuple):
    location: str
    file_format: str = ""
    columns: tuple[tuple[str, str], ...] = ()
    source: str = ""
    comparable: bool = True

    def matches(self, requested: ExternalDefinition, name_mapped_formats: Container[str] = ()) -> bool:
        return (
            requested.comparable
            and self.location.rstrip("/") == requested.location.rstrip("/")
            and self.file_format.lower() == requested.file_format.lower()
            and self.source == requested.source
            and _columns_match(
                self.columns, requested.columns, by_name=requested.file_format.lower() in name_mapped_formats
            )
        )


def _columns_match(
    existing: tuple[tuple[str, str], ...], requested: tuple[tuple[str, str], ...], *, by_name: bool
) -> bool:
    if not by_name:
        wanted = [name.lower() for name, _ in requested]
        if [name.lower() for name, _ in existing if name.lower() in wanted] != wanted:
            return False
    found = {name.lower(): comparable_type(column_type) for name, column_type in existing}
    if any(column_type for _, column_type in requested) and len(existing) != len(requested):
        return False
    return all(
        name.lower() in found and (not column_type or found[name.lower()] == comparable_type(column_type))
        for name, column_type in requested
    )


def external_action(
    requested: ExternalDefinition,
    existing: ExternalDefinition | None,
    owner: str | None,
    benchmark: str,
    name_mapped_formats: Container[str] = (),
) -> str:
    if existing is None:
        return CREATE
    if existing.matches(requested, name_mapped_formats):
        return KEEP
    if owner is not None and owner == benchmark:
        return REPLACE
    return REFUSE


def short_cause(error: Exception) -> str:
    text = redact_quoted_secrets(scrub_uri_credentials(" ".join(str(error).split()))).rstrip(".")
    text = text or type(error).__name__
    return text if len(text) <= _CAUSE_LIMIT else f"{text[:_CAUSE_LIMIT]}..."


class UploadManifests:
    def __init__(self, connect: Callable[[], UploadTarget], root: str) -> None:
        self._connect = cache(connect)
        self.root = f"{root.rstrip('/')}/"
        self._manifests: dict[str, dict[str, Any] | str] = {}
        self.causes: dict[str, str] = {}

    def read(self, table: str, location: str) -> dict[str, Any] | None:
        self.causes.pop(table, None)
        try:
            manifests = [self._read_one(table, part) for part in location.split("\n")]
            if len({manifest.get("benchmark") for manifest in manifests}) != 1:
                raise ValueError("its folders have manifests for different benchmarks")
        except ValueError as error:
            self.causes[table] = str(error)
            return None
        return manifests[0]

    def _read_one(self, table: str, location: str) -> dict[str, Any]:
        if not is_upload_location(location, self.root, table):
            raise ValueError(f"its location is not a BenchBox upload for this table under {self.root}")
        fingerprint = location.removeprefix(self.root).partition("/")[0]
        if fingerprint not in self._manifests:
            self._manifests[fingerprint] = self._load(fingerprint)
        manifest = self._manifests[fingerprint]
        if isinstance(manifest, str):
            raise ValueError(manifest)
        if table.lower() not in {name.lower() for name in manifest["tables"]}:
            raise ValueError(f"the manifest in {self.root}{fingerprint} does not list this table")
        return manifest

    def _load(self, fingerprint: str) -> dict[str, Any] | str:
        folder = f"{self.root}{fingerprint}"
        try:
            target = self._connect()
            stored = target.list_stored_files(fingerprint)
            return read_manifest(target, stored, fingerprint)[0]
        except ValueError as error:
            problem = f"no usable manifest in {folder}: {short_cause(error)}"
        except Exception as error:
            problem = f"cannot read the manifest in {folder}: {short_cause(error)}"
        logger.warning(f"BenchBox {problem}")
        return problem


class ExternalObjectGuardMixin:
    external_format: str | None
    external_name_mapped_formats: frozenset[str] = frozenset()
    external_refusal_error: type[Exception] = RuntimeError
    requested_table_format: str | None

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return {}

    @contextmanager
    def catalog_lookup(self, names: Iterable[str]) -> Iterator[None]:
        try:
            yield
        except Exception as error:
            unchanged = getattr(self, "table_mode", None) == "external" or getattr(
                self, "schema_is_namespace_only", False
            )
            claim = ", so no table was changed" if unchanged else ""
            raise self.external_refusal_error(
                f"Cannot look up the existing table(s) {', '.join(sorted(names))}{claim}: {short_cause(error)}"
            ) from error

    def definition_matches(self, existing: ExternalDefinition, requested: ExternalDefinition) -> bool:
        return existing.matches(requested, self.external_name_mapped_formats)

    def relation_objects(self, connection: Any, names: set[str]) -> list[tuple[str, str]]:
        return list(self.relation_kinds(connection, names).items())

    @staticmethod
    def requested_objects(objects: Iterable[tuple[str, str]], names: set[str]) -> list[tuple[str, str]]:
        return [(name, kind) for name, kind in objects if name.lower() in names]

    def unambiguous_relation_kinds(
        self, objects: Iterable[tuple[str, str]], stored: Callable[[str], str] | None = None
    ) -> dict[str, str]:
        found: dict[str, set[tuple[str, str]]] = {}
        for name, kind in objects:
            found.setdefault(name.lower(), set()).add((name, kind))
        collisions = sorted(
            f"{name} ({kind})"
            for folded, matches in found.items()
            if len(matches) > 1 or (stored and any(name != stored(folded) for name, _ in matches))
            for name, kind in matches
        )
        if collisions:
            raise self.external_refusal_error(
                f"External mode will not replace any of {', '.join(collisions)}: their names differ only by case, "
                "so BenchBox cannot tell which one the run would change. Nothing was changed. Use another database "
                "or schema, or drop or rename them yourself."
            )
        return {folded: next(iter(matches))[1] for folded, matches in found.items()}

    def unlisted_views(self, connection: Any) -> set[str]:
        return set()

    def refuse_to_replace_real_tables(self, connection: Any, table_names: Iterable[str]) -> None:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)

    def refuse_to_replace_tables_or_views(self, connection: Any, table_names: Iterable[str]) -> dict[str, str]:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)
        self.refuse_views(name for name, kind in kinds.items() if kind == VIEW)
        return kinds

    def refuse_unreadable(self, kinds: Mapping[str, str], readable: Iterable[str]) -> None:
        unreadable = sorted({name for name, kind in kinds.items() if kind == EXTERNAL_TABLE} - set(readable))
        if unreadable:
            raise self.external_refusal_error(
                f"External mode cannot read the details of the existing {EXTERNAL_TABLE}(s) {', '.join(unreadable)}, "
                "so no table was changed. Check your permissions, use another database or schema, or drop them "
                "yourself."
            )

    def refuse_real_tables(self, table_names: Iterable[str], subject: str = "External mode") -> None:
        real = sorted(table_names)
        if real:
            raise RuntimeError(
                f"{subject} will not replace the existing table(s) {', '.join(real)}: replacing a "
                "table can delete its data. Use another database or schema, or drop them yourself."
            )

    def refuse_unwritten_views(
        self,
        views: Iterable[tuple[str, str]],
        names: Iterable[str],
        *,
        is_marked: Callable[[], bool] = lambda: False,
    ) -> None:
        wanted = {name.lower() for name in names}
        existing = [(name, sql) for name, sql in views if name in wanted]
        if not existing:
            return
        import duckdb

        marked = is_marked()
        with duckdb.connect() as parser:
            foreign = sorted(name for name, sql in existing if not _is_benchbox_view(parser, name, sql, marked))
        if foreign:
            raise RuntimeError(
                f"External mode will not replace the view(s) {', '.join(foreign)}: BenchBox cannot show that it "
                "made them. Use another database or schema, or drop them yourself. If an older BenchBox version "
                "made them, --force datagen rebuilds the database."
            )

    def refuse_views(self, names: Iterable[str], subject: str = "External mode") -> None:
        views = sorted(names)
        if views:
            raise RuntimeError(
                f"{subject} will not replace the existing view(s) {', '.join(views)}. "
                "Use another database or schema, or drop them yourself."
            )

    def plan_external_tables(
        self,
        requested: Mapping[str, ExternalDefinition],
        existing: Mapping[str, ExternalDefinition],
        *,
        benchmark: str,
        manifests: UploadManifests | None = None,
        marks: Mapping[str, str] | None = None,
        advice: str = "",
    ) -> dict[str, str]:
        actions = {}
        causes: dict[str, str] = {}
        for table, definition in requested.items():
            current = existing.get(table)
            owner = None
            if current is not None and not self.definition_matches(current, definition):
                if marks is not None and table in marks:
                    owner = marks[table]
                    causes[table] = f"it is marked for benchmark {owner or 'unknown'}"
                elif manifests is not None:
                    owner = (manifests.read(table, current.location) or {}).get("benchmark")
                    causes[table] = manifests.causes.get(table) or f"its manifest names benchmark {owner or 'unknown'}"
            actions[table] = external_action(definition, current, owner, benchmark, self.external_name_mapped_formats)
        refused = [table for table, action in actions.items() if action == REFUSE]
        self.refuse_foreign_objects(
            (table for table in refused if not requested[table].comparable),
            "are wanted as CSV, whose settings BenchBox cannot compare, and BenchBox cannot show it made them for "
            f"this benchmark{advice}. Nothing was changed for them",
            causes=causes,
        )
        self.refuse_replacing((table for table in refused if requested[table].comparable), advice=advice, causes=causes)
        return actions

    def refuse_replacing(
        self,
        names: Iterable[str],
        kind: str = EXTERNAL_TABLE,
        advice: str = "",
        causes: Mapping[str, str] | None = None,
    ) -> None:
        self.refuse_foreign_objects(
            names,
            "cannot be confirmed to match what this run would create, and BenchBox cannot show it made them for "
            f"this benchmark{advice}. Nothing was changed for them",
            kind,
            causes=causes,
        )

    def refuse_foreign_external_tables(
        self, locations: Iterable[tuple[str, str]], root: str, subject: str = "External mode"
    ) -> None:
        self.refuse_foreign_objects(
            (name for name, location in locations if not is_upload_location(location, root, name)),
            f"do not point at a BenchBox upload under {root.rstrip('/')}/, so BenchBox did not create them",
            subject=subject,
        )

    def refuse_foreign_objects(
        self,
        names: Iterable[str],
        reason: str,
        kind: str = EXTERNAL_TABLE,
        subject: str = "External mode",
        causes: Mapping[str, str] | None = None,
    ) -> None:
        foreign = sorted(set(names))
        if foreign:
            grouped: dict[str, list[str]] = {}
            for name in foreign:
                if causes and name in causes:
                    grouped.setdefault(causes[name], []).append(name)
            detail = "".join(f"Cause for {', '.join(found)}: {cause}. " for cause, found in grouped.items())
            raise self.external_refusal_error(
                f"{subject} will not replace the {kind}(s) {', '.join(foreign)}: they {reason}. {detail}"
                "Use another database or schema, or drop them yourself."
            )

    def record_external_formats(self, formats: Mapping[str, str]) -> None:
        requested = getattr(self, "requested_table_format", None)
        mismatched = {table: found for table, found in formats.items() if requested and found != requested}
        if mismatched:
            found = sorted(set(mismatched.values()))
            raise ValueError(
                f"--table-format {requested} was requested, but the external source files are {' and '.join(found)} "
                f"for table(s) {', '.join(sorted(mismatched))}. Use a matching --table-format, or omit it."
            )
        for found_format in formats.values():
            self.record_external_format(found_format)

    def record_external_format(self, found: str) -> None:
        requested = getattr(self, "requested_table_format", None)
        if requested and requested != found:
            raise ValueError(
                f"--table-format {requested} was requested, but the external source files are {found}. "
                f"Use --table-format {found}, or omit it."
            )
        recorded = getattr(self, "external_format", None) or found
        self.external_format = found if recorded == found else "mixed"
