from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from typing import Any

from benchbox.platforms.base.dataset_upload import is_upload_location

TABLE = "table"
VIEW = "view"
EXTERNAL_TABLE = "external table"

DUCKDB_VIEWS_SQL = (
    "SELECT lower(view_name), sql FROM duckdb_views() "
    "WHERE NOT internal AND database_name = current_database() AND schema_name = current_schema()"
)
DUCKDB_RELATION_KINDS_SQL = (
    "SELECT lower(table_name), table_type FROM information_schema.tables "
    "WHERE table_catalog = current_database() AND table_schema = current_schema()"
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


class ExternalObjectGuardMixin:
    external_format: str | None
    requested_table_format: str | None

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return {}

    def unlisted_views(self, connection: Any) -> set[str]:
        return set()

    def refuse_to_replace_real_tables(self, connection: Any, table_names: Iterable[str]) -> None:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)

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

    def refuse_foreign_external_tables(
        self, locations: Iterable[tuple[str, str]], root: str, subject: str = "External mode"
    ) -> None:
        self.refuse_foreign_objects(
            (name for name, location in locations if not is_upload_location(location, root, name)),
            f"a BenchBox upload under {root.rstrip('/')}/",
            subject=subject,
        )

    def refuse_foreign_objects(
        self, names: Iterable[str], expected: str, kind: str = EXTERNAL_TABLE, subject: str = "External mode"
    ) -> None:
        foreign = sorted(set(names))
        if foreign:
            raise RuntimeError(
                f"{subject} will not replace the {kind}(s) {', '.join(foreign)}: they do not point at "
                f"{expected}, so BenchBox did not create them. Use another database or schema, or drop them "
                "yourself."
            )

    def record_external_format(self, found: str) -> None:
        requested = getattr(self, "requested_table_format", None)
        if requested and requested != found:
            raise ValueError(
                f"--table-format {requested} was requested, but the external source files are {found}. "
                f"Use --table-format {found}, or omit it."
            )
        recorded = getattr(self, "external_format", None) or found
        self.external_format = found if recorded == found else "mixed"
