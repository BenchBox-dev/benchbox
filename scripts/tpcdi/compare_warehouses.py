#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import cache, partial
from pathlib import Path
from typing import Any

import duckdb
import yaml

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit import audit_statements
from benchbox.core.tpcdi.ci_cells import CI_PLATFORM_OPTIONS
from benchbox.core.tpcdi.etl.render import execute_sql
from benchbox.core.tpcdi.hooks import TPCDIRuntime, default_runtime
from benchbox.core.tpcdi.platform_profile import SPLIT_AUDIT_MODIFICATION, TPCDIPlatformProfile, profile_for
from benchbox.core.tpcdi.schema import CORE_TABLES
from benchbox.utils.dialect_utils import SQLTranslationError, union_branches

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXPECTED = Path(__file__).resolve().with_name("EXPECTED_DIFFERENCES.yaml")
DEFAULT_DEPARTURES = REPO_ROOT / "benchbox" / "core" / "tpcdi" / "etl" / "DEPARTURES.yaml"

NATURAL_KEYS: dict[str, tuple[str, ...]] = {
    "dimaccount": ("accountid", "effectivedate"),
    "dimbroker": ("brokerid",),
    "dimcompany": ("companyid", "effectivedate"),
    "dimcustomer": ("customerid", "effectivedate"),
    "dimdate": ("sk_dateid",),
    "dimsecurity": ("symbol", "effectivedate"),
    "dimtime": ("sk_timeid",),
    "dimtrade": ("tradeid", "sk_createdateid", "sk_createtimeid"),
    "factcashbalances": ("sk_customerid", "sk_accountid", "sk_dateid"),
    "factholdings": ("tradeid", "currenttradeid"),
    "factmarkethistory": ("sk_securityid", "sk_dateid"),
    "factwatches": ("sk_customerid", "sk_securityid", "sk_dateid_dateplaced"),
    "financial": ("sk_companyid", "fi_year", "fi_qtr"),
    "industry": ("in_id",),
    "prospect": ("agencyid",),
    "statustype": ("st_id",),
    "taxrate": ("tx_id",),
    "tradetype": ("tt_id",),
}

MESSAGES_TABLE = "dimessages"
SECURITY_TABLE = "dimsecurity"
SECURITY_KEY = "sk_securityid"
CATALOGS = ("lhs", "rhs")
MESSAGE_COLUMNS = ("batchid", "messagetype", "messagesource", "messagetext")
AUDIT_ABSENT = "<absent>"
RUN_DURATION_MESSAGE_TYPES = ("Visibility_1", "Visibility_2")
EXPORT_MANIFEST = "manifest.json"
VISIBILITY_TYPES_SQL = ", ".join(f"'{message_type}'" for message_type in RUN_DURATION_MESSAGE_TYPES)

KINDS: dict[str, set[str]] = {
    "table_missing": {"table", "side"},
    "column_missing": {"table", "column", "side"},
    "column_type": {"table", "column", "left_type", "right_type"},
    "column_value": {"table", "column", "condition"},
    "rows_only": {"table", "side", "condition"},
    "messages": {"condition"},
    "audit": {"test", "batch", "left_result", "right_result"},
}
ENTRY_COMMON = {"id", "kind", "clause", "reason", "departure"}
SIDES = {"left", "right"}

NAIVE_TIMESTAMP_TYPES = {"TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP", "TIMESTAMP_NS"}
INTEGER_TYPES = {
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "UHUGEINT",
}
DECIMAL_PATTERN = re.compile(r"^DECIMAL\((\d+),\s*(\d+)\)$", re.IGNORECASE)

AuditRunner = Callable[[Path], list[tuple]]
Normalizer = Callable[[str, str, str], str]


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Expected:
    id: str
    kind: str
    clause: str
    reason: str
    departure: str | None
    fields: dict[str, object]

    def text(self, name: str) -> str:
        return str(self.fields[name])


@dataclass
class Difference:
    table: str
    kind: str
    subject: str
    count: int
    unexplained: int
    accepted_by: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return self.unexplained == 0


@dataclass
class TableReport:
    table: str
    left_rows: int | None
    right_rows: int | None
    key: list[str]
    differences: list[Difference] = field(default_factory=list)


@dataclass
class Report:
    left_name: str
    right_name: str
    tables: list[TableReport] = field(default_factory=list)
    messages: dict[str, dict[str, int]] = field(default_factory=dict)
    audit: list[dict[str, object]] = field(default_factory=list)
    differences: list[Difference] = field(default_factory=list)
    unused_entries: list[str] = field(default_factory=list)

    def all_differences(self) -> list[Difference]:
        found = list(self.differences)
        for table in self.tables:
            found.extend(table.differences)
        return found

    def unaccepted(self) -> list[Difference]:
        return [difference for difference in self.all_differences() if not difference.accepted]


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def load_departure_ids(path: Path) -> set[str]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    rows = data if isinstance(data, list) else (data or {}).get("departures", [])
    return {str(row["id"]) for row in rows}


def load_expected(path: Path, departures: Path | None = DEFAULT_DEPARTURES) -> list[Expected]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw = data.get("entries")
    if not isinstance(raw, list):
        raise ConfigError(f"{path}: 'entries' must be a list")
    departure_ids = load_departure_ids(departures) if departures is not None and departures.exists() else None
    entries: list[Expected] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ConfigError(f"{path}: every entry must be a mapping")
        entry_id = str(item.get("id", ""))
        kind = item.get("kind")
        if not entry_id or entry_id in seen:
            raise ConfigError(f"{path}: entry id missing or duplicated: {entry_id!r}")
        seen.add(entry_id)
        if kind not in KINDS:
            raise ConfigError(f"{entry_id}: unknown kind {kind!r}")
        required = (ENTRY_COMMON - {"departure"}) | KINDS[kind]
        missing = sorted(name for name in required if not str(item.get(name, "")).strip())
        if missing:
            raise ConfigError(f"{entry_id}: missing {', '.join(missing)}")
        unknown = sorted(set(item) - ENTRY_COMMON - KINDS[kind])
        if unknown:
            raise ConfigError(f"{entry_id}: unknown fields {', '.join(unknown)}")
        if "side" in KINDS[kind] and item["side"] not in SIDES:
            raise ConfigError(f"{entry_id}: side must be left or right")
        departure = item.get("departure")
        if departure_ids is not None and str(departure) not in departure_ids:
            raise ConfigError(f"{entry_id}: departure {departure!r} is not a row of {departures}")
        entries.append(
            Expected(
                id=entry_id,
                kind=kind,
                clause=str(item["clause"]),
                reason=str(item["reason"]),
                departure=None if departure is None else str(departure),
                fields={name: item[name] for name in KINDS[kind]},
            )
        )
    return entries


def matches(pattern: object, value: object) -> bool:
    return fnmatch.fnmatchcase(str(value).lower(), str(pattern).lower())


def type_scale(type_name: str) -> int | None:
    found = DECIMAL_PATTERN.match(type_name)
    return int(found.group(2)) if found else None


def type_class(type_name: str) -> str:
    upper = type_name.upper()
    if DECIMAL_PATTERN.match(upper):
        return "decimal"
    if upper in ("DOUBLE", "FLOAT"):
        return "float"
    if upper in INTEGER_TYPES:
        return "integer"
    if upper == "BOOLEAN":
        return "boolean"
    return "other"


def type_family(type_name: str) -> str:
    kind = type_class(type_name)
    scale = type_scale(type_name)
    if kind == "integer" or (kind == "decimal" and scale == 0):
        return "integer"
    if kind == "decimal":
        return f"decimal({scale})"
    return type_name.upper()


def normalized(reference: str, own_type: str, other_type: str) -> str:
    if own_type.upper() == other_type.upper():
        return reference
    own, other = type_class(own_type), type_class(other_type)
    numeric = {"decimal", "float", "integer", "boolean"}
    if own not in numeric or other not in numeric:
        return f"CAST({reference} AS VARCHAR)"
    value = f"CAST({reference} AS INTEGER)" if own == "boolean" else reference
    own = "integer" if own == "boolean" else own
    other = "integer" if other == "boolean" else other
    scales = [scale for scale in (type_scale(own_type), type_scale(other_type)) if scale is not None]
    if scales:
        scale = max(scales)
        if own == "float":
            value = f"ROUND(CAST({value} AS DOUBLE), {scale})"
        return f"CAST({value} AS DECIMAL(38,{scale}))"
    if "float" in (own, other):
        return f"CAST({value} AS DOUBLE)"
    return f"CAST({value} AS HUGEINT)"


def exact_common_type(left_type: str, right_type: str) -> str | None:
    if left_type == right_type:
        return left_type
    if left_type in INTEGER_TYPES and right_type in INTEGER_TYPES:
        return "BIGNUM" if "UHUGEINT" in (left_type, right_type) else "HUGEINT"
    left, right = DECIMAL_PATTERN.fullmatch(left_type), DECIMAL_PATTERN.fullmatch(right_type)
    if left and right:
        left_precision, left_scale = map(int, left.groups())
        right_precision, right_scale = map(int, right.groups())
        scale = max(left_scale, right_scale)
        precision = max(left_precision - left_scale, right_precision - right_scale) + scale
        return f"DECIMAL({precision},{scale})" if precision <= 38 else None
    if {left_type, right_type} == {"TIME", "TIME_NS"}:
        return "TIME_NS"
    return None


def exact_normalized(reference: str, own_type: str, other_type: str) -> str:
    target = exact_common_type(own_type, other_type)
    assert target is not None
    return reference if own_type == target else f"CAST({reference} AS {target})"


def stored(catalog: str) -> str:
    return f"{catalog}_file"


def connect(left: Path, right: Path, *, raw_export: bool = False) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(":memory:")
    for catalog, path in zip(CATALOGS, (left, right), strict=True):
        connection.execute(f"ATTACH '{path}' AS {stored(catalog)} (READ_ONLY)")
        connection.execute(f"ATTACH ':memory:' AS {catalog}")
    resolve = not raw_export and all(SECURITY_TABLE in list_tables(connection, stored(catalog)) for catalog in CATALOGS)
    for catalog in CATALOGS:
        tables = list_tables(connection, stored(catalog))
        for lowered, table in tables.items():
            security = tables[SECURITY_TABLE] if resolve and lowered != SECURITY_TABLE else None
            connection.execute(
                f"CREATE VIEW {source(catalog, table)} AS {projection(connection, catalog, table, security)}"
            )
    return connection


def projection(connection: duckdb.DuckDBPyConnection, catalog: str, table: str, security: str | None) -> str:
    columns = list_columns(connection, stored(catalog), table)
    if security is None or SECURITY_KEY not in columns:
        return f"SELECT * FROM {source(stored(catalog), table)}"
    key = quote(columns[SECURITY_KEY][0])
    return (
        f"SELECT t.* REPLACE (s.symbol || ' ' || CAST(s.effectivedate AS VARCHAR) AS {key}) "
        f"FROM {source(stored(catalog), table)} t "
        f"LEFT JOIN {source(stored(catalog), security)} s ON s.{SECURITY_KEY} = t.{key}"
    )


def list_tables(connection: duckdb.DuckDBPyConnection, catalog: str) -> dict[str, str]:
    rows = connection.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_catalog = ? AND table_schema = 'main' AND table_type = 'BASE TABLE'",
        [catalog],
    ).fetchall()
    return {name.lower(): name for (name,) in rows}


def list_columns(connection: duckdb.DuckDBPyConnection, catalog: str, table: str) -> dict[str, tuple[str, str]]:
    rows = connection.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_catalog = ? AND table_schema = 'main' AND table_name = ? ORDER BY ordinal_position",
        [catalog, table],
    ).fetchall()
    return {name.lower(): (name, data_type) for name, data_type in rows}


def source(catalog: str, table: str) -> str:
    return f"{catalog}.main.{quote(table)}"


def disjunction(entries: Sequence[Expected]) -> str:
    if not entries:
        return "FALSE"
    return " OR ".join(f"COALESCE(({entry.text('condition')}), FALSE)" for entry in entries)


def multiset_difference(
    left_table: str,
    right_table: str,
    left_cols: dict[str, tuple[str, str]],
    right_cols: dict[str, tuple[str, str]],
    columns: Sequence[str],
    normalize: Normalizer,
) -> str:
    def grouped(catalog: str, table: str, own: dict[str, tuple[str, str]], other: dict[str, tuple[str, str]]) -> str:
        values = [
            f"{normalize(quote(own[name][0]), own[name][1], other[name][1])} AS {quote(name)}" for name in columns
        ]
        return f"SELECT {', '.join([*values, 'count(*) AS n'])} FROM {source(catalog, table)} GROUP BY ALL"

    picks = [f"COALESCE(l.{quote(name)}, r.{quote(name)}) AS {quote(name)}" for name in columns]
    on = " AND ".join(f"l.{quote(name)} IS NOT DISTINCT FROM r.{quote(name)}" for name in columns) or "TRUE"
    return (
        f"(SELECT {', '.join([*picks, 'l.n AS left_n', 'r.n AS right_n'])} "
        f"FROM ({grouped('lhs', left_table, left_cols, right_cols)}) l "
        f"FULL JOIN ({grouped('rhs', right_table, right_cols, left_cols)}) r ON {on}) t"
    )


def tally(
    connection: duckdb.DuckDBPyConnection,
    from_clause: str,
    flagged: str,
    entries: Sequence[Expected],
    used: set[str],
    where: str = "TRUE",
    weight: str = "1",
) -> tuple[int, int, list[str]]:
    counted = f"SELECT COALESCE(sum({weight}) FILTER (WHERE {flagged}), 0) FROM {from_clause} WHERE {where}"
    differing = int(connection.execute(counted).fetchone()[0])
    if not differing or not entries:
        return differing, differing, []
    selects = [
        f"COALESCE(sum({weight}) FILTER (WHERE ({flagged}) AND NOT ({disjunction(entries)})), 0)",
    ]
    selects.extend(
        f"COALESCE(sum({weight}) FILTER (WHERE ({flagged}) AND COALESCE(({entry.text('condition')}), FALSE)), 0)"
        for entry in entries
    )
    row = connection.execute(f"SELECT {', '.join(selects)} FROM {from_clause} WHERE {where}").fetchone()
    accepted_by = [entry.id for entry, hits in zip(entries, row[1:], strict=True) if hits]
    used.update(accepted_by)
    return differing, int(row[0]), accepted_by


def entries_of(entries: Sequence[Expected], kind: str, **selectors: str) -> list[Expected]:
    return [
        entry
        for entry in entries
        if entry.kind == kind and all(matches(entry.fields[name], value) for name, value in selectors.items())
    ]


def entries_on_side(entries: Sequence[Expected], side: str) -> list[Expected]:
    return [entry for entry in entries if entry.fields["side"] == side]


def keys_are_unique(connection: duckdb.DuckDBPyConnection, catalog: str, table: str, key: Sequence[str]) -> bool:
    columns = ", ".join(quote(name) for name in key)
    duplicated = connection.execute(
        f"SELECT count(*) FROM (SELECT 1 FROM {source(catalog, table)} GROUP BY {columns} HAVING count(*) > 1)"
    ).fetchone()[0]
    return duplicated == 0


def structure_differences(
    table: str,
    left_cols: dict[str, tuple[str, str]],
    right_cols: dict[str, tuple[str, str]],
    entries: Sequence[Expected],
    used: set[str],
    *,
    raw_export: bool,
) -> list[Difference]:
    found: list[Difference] = []
    for side, present, absent in (("left", left_cols, right_cols), ("right", right_cols, left_cols)):
        for lowered, (name, _) in present.items():
            if lowered in absent:
                continue
            chosen = entries_on_side(entries_of(entries, "column_missing", table=table, column=name), side)
            used.update(entry.id for entry in chosen)
            found.append(
                Difference(table, f"column_only_{side}", name, 1, 0 if chosen else 1, [entry.id for entry in chosen])
            )
    for lowered, (name, left_type) in left_cols.items():
        if lowered not in right_cols:
            continue
        right_type = right_cols[lowered][1]
        if (
            raw_export
            and table.lower() == MESSAGES_TABLE
            and lowered == "messagedateandtime"
            and {left_type, right_type} <= NAIVE_TIMESTAMP_TYPES
        ):
            continue
        comparable = not raw_export or exact_common_type(left_type, right_type) is not None
        if comparable and (
            type_family(left_type) == type_family(right_type)
            or (raw_export and {left_type, right_type} == {"TIME", "TIME_NS"})
        ):
            continue
        chosen = [
            entry
            for entry in entries_of(entries, "column_type", table=table, column=name)
            if comparable
            and matches(entry.fields["left_type"], left_type)
            and matches(entry.fields["right_type"], right_type)
        ]
        used.update(entry.id for entry in chosen)
        found.append(
            Difference(
                table,
                "column_type",
                f"{name} {left_type} vs {right_type}",
                1,
                0 if chosen else 1,
                [e.id for e in chosen],
            )
        )
    return found


def equality(
    own_cols: dict[str, tuple[str, str]],
    other_cols: dict[str, tuple[str, str]],
    columns: Sequence[str],
    own_alias: str,
    other_alias: str,
    null_safe: bool,
    normalize: Normalizer,
) -> str:
    operator = "IS NOT DISTINCT FROM" if null_safe else "="
    terms = []
    for lowered in columns:
        own_name, own_type = own_cols[lowered]
        other_name, other_type = other_cols[lowered]
        terms.append(
            f"{normalize(f'{own_alias}.{quote(own_name)}', own_type, other_type)} {operator} "
            f"{normalize(f'{other_alias}.{quote(other_name)}', other_type, own_type)}"
        )
    return " AND ".join(terms) if terms else "TRUE"


def compare_table(
    connection: duckdb.DuckDBPyConnection,
    table: str,
    left_table: str,
    right_table: str,
    entries: Sequence[Expected],
    used: set[str],
    *,
    raw_export: bool,
) -> TableReport:
    normalize = exact_normalized if raw_export else normalized
    left_cols = list_columns(connection, "lhs", left_table)
    right_cols = list_columns(connection, "rhs", right_table)
    left_rows = connection.execute(f"SELECT count(*) FROM {source('lhs', left_table)}").fetchone()[0]
    right_rows = connection.execute(f"SELECT count(*) FROM {source('rhs', right_table)}").fetchone()[0]
    report = TableReport(left_table, left_rows, right_rows, [])
    report.differences.extend(
        structure_differences(left_table, left_cols, right_cols, entries, used, raw_export=raw_export)
    )
    common = [
        name
        for name, (_, left_type) in left_cols.items()
        if name in right_cols and (not raw_export or exact_common_type(left_type, right_cols[name][1]) is not None)
    ]
    key = [name for name in NATURAL_KEYS.get(table, ()) if name in common]
    if key and len(key) != len(NATURAL_KEYS[table]):
        key = []
    if key and not (
        keys_are_unique(connection, "lhs", left_table, [left_cols[name][0] for name in key])
        and keys_are_unique(connection, "rhs", right_table, [right_cols[name][0] for name in key])
    ):
        report.differences.append(Difference(left_table, "key_not_unique", ", ".join(key), 1, 1))
        key = []
    report.key = key
    match_columns = key or common
    totals = {"left": 0, "right": 0}
    for side, catalog, own_table, own_cols, other_catalog, other_table, other_cols in (
        ("left", "lhs", left_table, left_cols, "rhs", right_table, right_cols),
        ("right", "rhs", right_table, right_cols, "lhs", left_table, left_cols),
    ):
        chosen = entries_on_side(entries_of(entries, "rows_only", table=left_table), side)
        if key:
            match = equality(own_cols, other_cols, key, "t", "o", null_safe=raw_export, normalize=normalize)
            total, unexplained, accepted_by = tally(
                connection,
                f"{source(catalog, own_table)} t",
                "TRUE",
                chosen,
                used,
                f"NOT EXISTS (SELECT 1 FROM {source(other_catalog, other_table)} o WHERE {match})",
            )
        else:
            own, other = ("left_n", "right_n") if side == "left" else ("right_n", "left_n")
            total, unexplained, accepted_by = tally(
                connection,
                multiset_difference(left_table, right_table, left_cols, right_cols, match_columns, normalize),
                f"COALESCE({own}, 0) > COALESCE({other}, 0)",
                chosen,
                used,
                weight=f"{own} - COALESCE({other}, 0)",
            )
        totals[side] = total
        if total:
            report.differences.append(
                Difference(left_table, f"rows_only_{side}", f"{total} rows", total, unexplained, accepted_by)
            )
    if left_rows - right_rows != totals["left"] - totals["right"]:
        gap = abs(left_rows - right_rows - totals["left"] + totals["right"])
        report.differences.append(Difference(left_table, "row_count", f"{left_rows} vs {right_rows}", gap, gap))
    if not key:
        return report
    join = (
        f"{source('lhs', left_table)} l JOIN {source('rhs', right_table)} r ON "
        f"{equality(left_cols, right_cols, key, 'l', 'r', null_safe=raw_export, normalize=normalize)}"
    )
    for lowered in common:
        if lowered in key:
            continue
        left_name, left_type = left_cols[lowered]
        right_name, right_type = right_cols[lowered]
        flagged = (
            f"NOT ({normalize(f'l.{quote(left_name)}', left_type, right_type)} IS NOT DISTINCT FROM "
            f"{normalize(f'r.{quote(right_name)}', right_type, left_type)})"
        )
        chosen = entries_of(entries, "column_value", table=left_table, column=left_name)
        total, unexplained, accepted_by = tally(connection, join, flagged, chosen, used)
        if total:
            report.differences.append(
                Difference(left_table, "column_value", left_name, total, unexplained, accepted_by)
            )
    return report


def message_groups(
    catalog: str,
    table: str,
    columns: dict[str, tuple[str, str]],
    other: dict[str, tuple[str, str]],
    fields: Sequence[str],
    *,
    raw_export: bool,
) -> str:
    values = []
    for name in fields:
        column, own_type = columns[name]
        value = quote(column)
        if raw_export:
            value = exact_normalized(value, own_type, other[name][1])
            if name == "messagedata":
                kind = quote(columns["messagetype"][0])
                value = f"CASE WHEN {kind} IN ({VISIBILITY_TYPES_SQL}) THEN NULL ELSE {value} END"
        else:
            value = f"CAST({value} AS {'BIGINT' if name == 'batchid' else 'VARCHAR'})"
        values.append(f"{value} AS {name}")
    return f"SELECT {', '.join(values)}, count(*) AS n FROM {source(catalog, table)} GROUP BY ALL"


def visibility_2_sets(connection: duckdb.DuckDBPyConnection, groups: str) -> dict[object, set[tuple]]:
    rows = connection.execute(
        f"SELECT batchid, messagesource, messagetext FROM ({groups}) WHERE messagetype = 'Visibility_2'"
    ).fetchall()
    sets: dict[object, set[tuple]] = {}
    for batch, *message in rows:
        sets.setdefault(batch, set()).add(tuple(message))
    return sets


def run_duration_batches(present: dict[object, set[tuple]], absent: dict[object, set[tuple]]) -> dict[int, int]:
    if not absent:
        return {}
    return {
        int(batch): len(messages)
        for batch, messages in present.items()
        if batch is not None
        and batch not in absent
        and messages == set().union(*(other for key, other in present.items() if key != batch))
    }


def compare_messages(
    connection: duckdb.DuckDBPyConnection,
    left_table: str,
    right_table: str,
    entries: Sequence[Expected],
    used: set[str],
    report: Report,
    *,
    raw_export: bool,
) -> TableReport:
    left_cols = list_columns(connection, "lhs", left_table)
    right_cols = list_columns(connection, "rhs", right_table)
    fields = (*MESSAGE_COLUMNS, "messagedata") if raw_export else MESSAGE_COLUMNS
    table = TableReport(left_table, None, None, list(fields))
    if raw_export:
        table.differences.extend(
            structure_differences(left_table, left_cols, right_cols, entries, used, raw_export=True)
        )
    absent = [name for name in fields if name not in left_cols or name not in right_cols]
    if absent:
        table.differences.append(Difference(left_table, "messages_columns_missing", ", ".join(absent), 1, 1))
        return table
    table.left_rows = connection.execute(f"SELECT count(*) FROM {source('lhs', left_table)}").fetchone()[0]
    table.right_rows = connection.execute(f"SELECT count(*) FROM {source('rhs', right_table)}").fetchone()[0]
    if raw_export and any(exact_common_type(left_cols[name][1], right_cols[name][1]) is None for name in fields):
        return table
    left_groups = message_groups("lhs", left_table, left_cols, right_cols, fields, raw_export=raw_export)
    right_groups = message_groups("rhs", right_table, right_cols, left_cols, fields, raw_export=raw_export)
    on = " AND ".join(f"l.{name} IS NOT DISTINCT FROM r.{name}" for name in fields)
    pick = ", ".join(f"COALESCE(l.{name}, r.{name}) AS {name}" for name in fields)
    grouped = (
        f"(SELECT {pick}, l.n AS left_count, r.n AS right_count "
        f"FROM ({left_groups}) l FULL JOIN ({right_groups}) r ON {on}) g"
    )
    flagged = (
        "left_count IS NULL OR right_count IS NULL OR "
        f"(left_count <> right_count AND (messagetype IS NULL OR messagetype NOT IN ({VISIBILITY_TYPES_SQL})))"
    )
    left_sets = visibility_2_sets(connection, left_groups)
    right_sets = visibility_2_sets(connection, right_groups)
    one_sided = (
        (report.left_name, run_duration_batches(left_sets, right_sets)),
        (report.right_name, run_duration_batches(right_sets, left_sets)),
    )
    batches = sorted(batch for _, found in one_sided for batch in found)
    if batches:
        listed = ", ".join(str(batch) for batch in batches)
        flagged = f"({flagged}) AND NOT COALESCE(messagetype = 'Visibility_2' AND batchid IN ({listed}), FALSE)"
    total, unexplained, accepted_by = tally(connection, grouped, flagged, entries_of(entries, "messages"), used)
    if total:
        table.differences.append(Difference(left_table, "messages", f"{total} groups", total, unexplained, accepted_by))
    for name, found in one_sided:
        for batch, count in sorted(found.items()):
            subject = f"Visibility_2 batch {batch} ran on {name} only, {count} groups"
            table.differences.append(Difference(left_table, "messages", subject, count, 0, ["run-duration"]))
    for side, groups in (("left", left_groups), ("right", right_groups)):
        rows = connection.execute(
            f"SELECT batchid, messagetype, sum(n) FROM ({groups}) "
            "GROUP BY batchid, messagetype ORDER BY batchid, messagetype"
        ).fetchall()
        report.messages[side] = {f"batch {batch} {kind}": int(count) for batch, kind, count in rows}
    return table


def audit_profile(modifications: Sequence[str], engine: TPCDIPlatformProfile | None = None) -> TPCDIPlatformProfile:
    profile = engine or profile_for("duckdb")
    assert profile is not None
    return replace(
        profile,
        appendix_modifications=tuple(name for name in modifications if name != SPLIT_AUDIT_MODIFICATION),
        split_audit=SPLIT_AUDIT_MODIFICATION in modifications,
    )


@cache
def audit_sql(modifications: tuple[str, ...]) -> str:
    return load_appendix_sql("audit", profile=audit_profile(modifications)).sql


def audit_sql_sha256(modifications: Sequence[str]) -> str:
    return hashlib.sha256(audit_sql(tuple(modifications)).encode("utf-8")).hexdigest()


def noop_modifications(modifications: Sequence[str]) -> list[str]:
    original = audit_sql(())
    return [name for name in modifications if name != SPLIT_AUDIT_MODIFICATION and audit_sql((name,)) == original]


@dataclass(frozen=True)
class AuditPiece:
    index: int
    test: str
    test_exact: bool
    batch: str | None
    description: str
    sql: str

    @property
    def label(self) -> str:
        return f"{self.test} / {self.description}" + (
            f" / batch {self.batch}" if self.batch not in (None, "null") else ""
        )

    def matches(self, test: str, batch: str, description: str) -> bool:
        if description != self.description or self.batch not in (None, batch):
            return False
        return test == self.test if self.test_exact else test.startswith(self.test)


def audit_pieces(sql: str) -> list[AuditPiece]:
    pieces: list[AuditPiece] = []
    for index, branch in enumerate(union_branches(sql, "duckdb")):
        test, batch, _, description = branch.projections
        pieces.append(
            AuditPiece(
                index,
                test.first_literal if test.first_literal is not None else test.sql,
                test.literal is not None,
                "null" if batch.is_null else batch.literal,
                description.literal if description.literal is not None else description.sql,
                branch.sql,
            )
        )
    return pieces


def changed_names(modifications: Sequence[str], baseline: Sequence[str]) -> list[str]:
    return [name for name in modifications if name != SPLIT_AUDIT_MODIFICATION and name not in baseline]


def modified_pieces(modifications: Sequence[str], baseline: Sequence[str] = ()) -> dict[AuditPiece, list[str]]:
    original = audit_pieces(audit_sql(()))
    shape = [replace(piece, sql="") for piece in original]
    if baseline:
        compared = [(changed_names(modifications, baseline), tuple(baseline), tuple(modifications))]
    else:
        compared = [([name], (), (name,)) for name in modifications]
    result: dict[AuditPiece, set[str]] = {}
    for names, left, right in compared:
        before_pieces, after_pieces = audit_pieces(audit_sql(left)), audit_pieces(audit_sql(right))
        if [replace(piece, sql="") for piece in after_pieces] != shape:
            raise ValueError(f"{','.join(names)}: the rewrite changes the audit's rows, not only how they are computed")
        for piece, before, after in zip(original, before_pieces, after_pieces, strict=True):
            if before.sql != after.sql:
                result.setdefault(piece, set()).update(names)
    return {piece: sorted(names) for piece, names in result.items()}


def run_official_audit(path: Path, memory_limit: str | None = None, modifications: Sequence[str] = ()) -> list[tuple]:
    profile = audit_profile(modifications)
    statements = audit_statements(profile)
    connection = duckdb.connect(str(path), read_only=True)
    if memory_limit:
        connection.execute("SET memory_limit = ?", [memory_limit])
    try:
        rows: list[tuple] = []
        for statement in statements:
            rows.extend(connection.execute(statement).fetchall())
        return list(dict.fromkeys(rows)) if profile.split_audit else rows
    finally:
        connection.close()


def load_warehouse(path: Path, connection: Any, runtime: TPCDIRuntime, analyze: Callable[[Any, str], None]) -> None:
    source = duckdb.connect(str(path), read_only=True)
    try:
        for schema in CORE_TABLES.values():
            name = schema["name"]
            columns = [(column, kind) for column, kind, *_ in source.execute(f"DESCRIBE {quote(name)}").fetchall()]
            as_text = ", ".join(f"CAST({quote(column)} AS VARCHAR) AS {column.lower()}" for column, _ in columns)
            rows = source.sql(f"SELECT {as_text} FROM {quote(name)}").to_arrow_table()
            relation = f"proof_source_{name}"
            typed = ", ".join(
                f"CAST({column} AS {runtime.profile.type_map.get(kind, kind)}) AS {column}" for column, kind in columns
            )
            execute_sql(connection, f"DROP TABLE IF EXISTS {name}", runtime)
            runtime.hooks.load_arrow(connection, relation, rows)
            execute_sql(connection, f"CREATE TABLE {name} AS SELECT {typed} FROM {relation}", runtime)
            runtime.hooks.drop_table(connection, relation)
            analyze(connection, name.lower())
    finally:
        source.close()


def engine_audit(platform: str, options: Mapping[str, str], scratch: Path) -> Callable[..., list[tuple]]:
    from benchbox.platforms import get_platform_adapter

    engine = profile_for(platform, "sql")
    if engine is None:
        raise ConfigError(f"{platform}: no TPC-DI SQL profile")
    database = (
        {"database_path": str(scratch / "engine.duckdb")} if platform == "duckdb" else {"database": "tpcdi_audit_proof"}
    )
    ci_options = dict(option.split("=", 1) for option in CI_PLATFORM_OPTIONS.get(platform, ()))
    adapter = get_platform_adapter(platform, **{**ci_options, **database, **options})
    connection = adapter.create_connection()
    if hasattr(connection, "autocommit"):
        connection.commit()
        connection.autocommit = True
    hooks = adapter.tpcdi_hooks()
    runtime = TPCDIRuntime(engine, hooks) if hooks else default_runtime()
    loaded: list[Path] = []

    def run(path: Path, modifications: Sequence[str]) -> list[tuple]:
        if loaded != [path]:
            load_warehouse(path, connection, runtime, getattr(adapter, "analyze_table", lambda *_: None))
            loaded[:] = [path]
        profile = audit_profile(modifications, engine)
        rows: list[tuple] = []
        for statement in audit_statements(profile):
            rows.extend(map(tuple, runtime.hooks.execute(connection, statement).fetchall()))
        return list(dict.fromkeys(rows)) if profile.split_audit else rows

    return run


def scoped(tables: dict[str, str], scope: Collection[str] | None) -> dict[str, str]:
    return tables if scope is None else {lowered: name for lowered, name in tables.items() if lowered in scope}


def export_scope() -> set[str]:
    return {name.lower() for name in CORE_TABLES}


def verify_export_manifest(directory: Path) -> dict[str, dict]:
    path = directory / EXPORT_MANIFEST
    if not path.is_file():
        raise ConfigError(f"{directory}: no {EXPORT_MANIFEST}; this is not a warehouse export")
    tables = json.loads(path.read_text(encoding="utf-8"))["tables"]
    for name, entry in tables.items():
        parquet = directory / f"{name}.parquet"
        if not parquet.is_file():
            raise ConfigError(f"{directory}: {parquet.name} is listed in the manifest but missing")
        with parquet.open("rb") as handle:
            checksum = hashlib.file_digest(handle, "sha256").hexdigest()
        if checksum != entry["sha256"]:
            raise ConfigError(f"{parquet}: checksum differs from the manifest")
    return tables


def load_export(directory: Path, database: Path) -> Path:
    tables = verify_export_manifest(directory)
    connection = duckdb.connect(str(database))
    try:
        for schema in CORE_TABLES.values():
            name = schema["name"]
            if name not in tables:
                raise ConfigError(f"{directory}: the export has no table {name}")
            parquet = str(directory / f"{name}.parquet")
            oversized = connection.execute(
                "SELECT name FROM parquet_schema(?) WHERE precision > 38", [parquet]
            ).fetchall()
            if oversized:
                columns = ", ".join(column for (column,) in oversized)
                raise ConfigError(f"{name}: DuckDB cannot read these decimals losslessly: {columns}")
            connection.execute(f"CREATE TABLE {quote(name)} AS SELECT * FROM read_parquet(?)", [parquet])
            loaded = connection.execute(f"SELECT count(*) FROM {quote(name)}").fetchone()[0]
            if loaded != tables[name]["rows"]:
                raise ConfigError(f"{name}: loaded {loaded} rows but the manifest lists {tables[name]['rows']}")
    finally:
        connection.close()
    return database


def audit_outcomes(rows: Sequence[tuple]) -> dict[tuple[str, str, str], list[str]]:
    outcomes: dict[tuple[str, str, str], list[str]] = {}
    for test, batch, result, description in rows:
        outcomes.setdefault((str(test), "null" if batch is None else str(batch), str(description)), []).append(
            str(result)
        )
    return {key: sorted(results) for key, results in outcomes.items()}


def compare_audits(
    left_rows: Sequence[tuple],
    right_rows: Sequence[tuple],
    entries: Sequence[Expected],
    used: set[str],
    report: Report,
) -> None:
    left, right = audit_outcomes(left_rows), audit_outcomes(right_rows)
    for key in sorted(set(left) | set(right)):
        test, batch, description = key
        left_result = ",".join(left.get(key, [AUDIT_ABSENT]))
        right_result = ",".join(right.get(key, [AUDIT_ABSENT]))
        report.audit.append(
            {
                "test": test,
                "batch": batch,
                "description": description,
                "left": left_result,
                "right": right_result,
            }
        )
        if left_result == right_result and all(result == "OK" for result in left.get(key, [AUDIT_ABSENT])):
            continue
        chosen = [
            entry
            for entry in entries_of(entries, "audit", test=test, batch=batch)
            if matches(entry.fields["left_result"], left_result) and matches(entry.fields["right_result"], right_result)
        ]
        used.update(entry.id for entry in chosen)
        report.differences.append(
            Difference(
                "audit",
                "audit_outcome",
                f"{test} batch {batch}: {left_result} vs {right_result}",
                1,
                0 if chosen else 1,
                [entry.id for entry in chosen],
            )
        )


def compare(
    left: Path,
    right: Path,
    entries: Sequence[Expected],
    left_name: str = "left",
    right_name: str = "right",
    audit: AuditRunner | None = None,
    scope: Collection[str] | None = None,
    *,
    raw_export: bool = False,
) -> Report:
    connection = connect(left, right, raw_export=raw_export)
    report = Report(left_name, right_name)
    used: set[str] = set()
    try:
        left_tables = scoped(list_tables(connection, stored("lhs")), scope)
        right_tables = scoped(list_tables(connection, stored("rhs")), scope)
        for lowered in sorted(set(left_tables) | set(right_tables)):
            if lowered not in left_tables or lowered not in right_tables:
                side = "left" if lowered in left_tables else "right"
                name = left_tables.get(lowered) or right_tables[lowered]
                chosen = entries_on_side(entries_of(entries, "table_missing", table=name), side)
                used.update(entry.id for entry in chosen)
                report.differences.append(
                    Difference(name, f"table_only_{side}", name, 1, 0 if chosen else 1, [e.id for e in chosen])
                )
                continue
            if lowered == MESSAGES_TABLE:
                table = compare_messages(
                    connection,
                    left_tables[lowered],
                    right_tables[lowered],
                    entries,
                    used,
                    report,
                    raw_export=raw_export,
                )
            else:
                table = compare_table(
                    connection,
                    lowered,
                    left_tables[lowered],
                    right_tables[lowered],
                    entries,
                    used,
                    raw_export=raw_export,
                )
            report.tables.append(table)
    finally:
        connection.close()
    if audit is not None:
        compare_audits(audit(left), audit(right), entries, used, report)
    report.unused_entries = [entry.id for entry in entries if entry.id not in used]
    return report


def render(report: Report) -> str:
    lines = []
    for table in report.tables:
        lines.append(
            f"table {table.table}: rows {report.left_name}={table.left_rows} {report.right_name}={table.right_rows} "
            f"key={','.join(table.key) or '-'}"
        )
    for side, name in (("left", report.left_name), ("right", report.right_name)):
        for label, count in report.messages.get(side, {}).items():
            lines.append(f"DImessages {name} {label}: {count}")
    for row in report.audit:
        lines.append(
            f"audit {row['test']} batch {row['batch']}: {report.left_name}={row['left']} {report.right_name}={row['right']}"
        )
    for difference in report.all_differences():
        status = "ACCEPTED" if difference.accepted else "FINDING"
        by = f" by {','.join(difference.accepted_by)}" if difference.accepted_by else ""
        lines.append(
            f"{status} table={difference.table} kind={difference.kind} {difference.subject} "
            f"unexplained={difference.unexplained} of {difference.count}{by}"
        )
    for entry_id in report.unused_entries:
        lines.append(f"UNUSED expected difference {entry_id}")
    unaccepted = report.unaccepted()
    tables = sorted({difference.table for difference in unaccepted})
    lines.append(f"RESULT: {len(unaccepted)} unaccepted differences" + (f" in {', '.join(tables)}" if tables else ""))
    return "\n".join(lines)


def render_audit(rows: Sequence[tuple]) -> tuple[str, int]:
    lines = []
    failed = 0
    for (test, batch, description), results in sorted(audit_outcomes(rows).items()):
        lines.append(f"audit {test} batch {batch}: {','.join(results)} ({description})")
        failed += sum(result != "OK" for result in results)
    lines.append(
        f"RESULT: {sum(len(results) for results in audit_outcomes(rows).values())} audit rows, {failed} not OK"
    )
    return "\n".join(lines), failed


def render_audit_proof(
    original_rows: Sequence[tuple],
    modified_rows: Sequence[tuple],
    original_sha256: str,
    modified_sha256: str,
    modifications: Sequence[str],
) -> tuple[str, int, dict]:
    original, modified = audit_outcomes(original_rows), audit_outcomes(modified_rows)
    lines = [
        f"audit modifications: {','.join(modifications)}",
        f"audit SQL original sha256={original_sha256}",
        f"audit SQL modified sha256={modified_sha256}",
    ]
    rows, differing = [], 0
    for key in sorted(set(original) | set(modified)):
        test, batch, description = key
        before = ",".join(original.get(key, [AUDIT_ABSENT]))
        after = ",".join(modified.get(key, [AUDIT_ABSENT]))
        differing += before != after
        lines.append(f"audit {test} batch {batch}: original={before} modified={after} ({description})")
        rows.append({"test": test, "batch": batch, "description": description, "original": before, "modified": after})
    not_ok = sum(result != "OK" for results in original.values() for result in results)
    lines.append(f"RESULT: {len(rows)} audit rows, {differing} differ between original and modified, {not_ok} not OK")
    proof = {
        "modifications": list(modifications),
        "original_sha256": original_sha256,
        "modified_sha256": modified_sha256,
        "rows": rows,
        "differing": differing,
        "original_not_ok": not_ok,
    }
    return "\n".join(lines), differing, proof


def message_cases() -> dict[str, tuple[list[str], list[str]]]:
    cases = {
        "missing_validation": (
            ["DELETE FROM DImessages WHERE BatchID = 1 AND MessageType = 'Validation'"],
            ["DImessages validation reports"],
        ),
        "invalid_validation_counts": (
            [
                """UPDATE DImessages SET MessageData = '2147480000'
                   WHERE BatchID = 1 AND MessageType = 'Validation'
                     AND MessageSource IN ('DimCompany', 'DimCustomer', 'DimTrade', 'FactHoldings',
                                           'FactMarketHistory', 'FactWatches')
                     AND MessageText IN ('Row count', 'Inactive customers')""",
                """UPDATE DImessages SET MessageData = '-1'
                   WHERE BatchID = 1 AND MessageType = 'Validation'
                     AND MessageSource = 'DimSecurity' AND MessageText = 'Row count'""",
                """UPDATE DImessages SET MessageData = '1'
                   WHERE BatchID = 0 AND MessageType = 'Validation'
                     AND MessageSource = 'FactHoldings' AND MessageText = 'Row count'""",
                """UPDATE DImessages SET MessageData = '-1'
                   WHERE BatchID = 2 AND MessageType = 'Validation'
                     AND MessageSource = 'FactHoldings' AND MessageText = 'Row count'""",
            ],
            [
                "DImessages initial condition",
                "DimCustomer inactive customers",
                "DimSecurity row count",
                "DimCompany row count",
                "FactWatches row count",
                "FactWatches active watches",
                "DimTrade row count",
                "FactMarketHistory row count",
                "FactHoldings row count",
                "Batch row count: ",
                "Batch joined row count: ",
            ],
        ),
        "extra_customer_alerts": (
            [
                f"""INSERT INTO DImessages
                    SELECT * REPLACE ('Alert' AS MessageType, '{message}' AS MessageText)
                    FROM DImessages WHERE BatchID = 1 AND MessageType = 'PCR' LIMIT 1"""
                for message in ("DOB out of range", "Invalid customer tier")
            ],
            ["DimCustomer age range alerts", "DimCustomer customer tier alerts"],
        ),
        "invalid_visibility_counts": (
            [
                """UPDATE DImessages SET MessageData = '-1'
                   WHERE MessageType = 'Visibility_1' AND MessageText = 'Row count joined'""",
                """UPDATE DImessages SET MessageData = '-1'
                   WHERE MessageType = 'Visibility_2' AND MessageText = 'Row count'""",
            ],
            ["Data visibility row counts: ", "Data visibility joined row counts: "],
        ),
    }
    return cases


def attribute_cases() -> dict[str, tuple[list[str], list[str]]]:
    cases = {
        "invalid_broker": (
            [
                """UPDATE DimBroker SET BatchID = 2, IsCurrent = 0,
                       EffectiveDate = DATE '1900-01-01', EndDate = DATE '2000-01-01'
                   WHERE rowid = 0"""
            ],
            ["DimBroker BatchID", "DimBroker IsCurrent", "DimBroker EffectiveDate", "DimBroker EndDate"],
        ),
        "invalid_account": (
            [
                """UPDATE DimAccount SET Status = 'bad', TaxStatus = 9
                   WHERE rowid = (SELECT min(rowid) FROM DimAccount WHERE BatchID = 1)"""
            ],
            ["DimAccount Status", "DimAccount TaxStatus"],
        ),
        "invalid_customer": (
            [
                """UPDATE DimCustomer SET Status = 'bad', Gender = 'X', TaxID = 'bad',
                       Phone1 = 'bad', Phone2 = 'bad', Phone3 = 'bad',
                       Email1 = 'bad', Email2 = 'bad' WHERE rowid = 0""",
                """UPDATE DimCustomer SET MarketingNameplate = 'bad'
                   WHERE IsCurrent = 1 AND AgencyID IS NOT NULL""",
            ],
            [
                f"DimCustomer {name}"
                for name in (
                    "Status",
                    "Gender",
                    "TaxID",
                    "Phone1",
                    "Phone2",
                    "Phone3",
                    "Email1",
                    "Email2",
                    "demographic fields",
                )
            ],
        ),
        "invalid_security": (
            ["UPDATE DimSecurity SET Status = 'bad', ExchangeID = 'bad', Issue = 'bad' WHERE rowid = 0"],
            ["DimSecurity Status", "DimSecurity ExchangeID", "DimSecurity Issue"],
        ),
        "invalid_company": (
            [
                """UPDATE DimCompany SET Name = 'Duplicate', Status = 'bad', Industry = 'bad',
                       SPrating = 'bad', Country = 'bad'
                   WHERE CompanyID IN (SELECT DISTINCT CompanyID FROM DimCompany ORDER BY CompanyID LIMIT 2)"""
            ],
            [f"DimCompany {name}" for name in ("Status", "distinct names", "Industry", "SPrating", "Country")],
        ),
        "misaligned_company_history": (
            [
                """UPDATE DimCompany SET EndDate = DATE '1901-01-01'
                   WHERE rowid = (SELECT min(rowid) FROM DimCompany WHERE EndDate = DATE '9999-12-31')"""
            ],
            ["DimCompany EndDate"],
        ),
    }
    return cases


def fact_cases() -> dict[str, tuple[list[str], list[str]]]:
    early_date_key = "(SELECT SK_DateID FROM DimDate ORDER BY DateValue LIMIT 1)"
    late_date_key = "(SELECT SK_DateID FROM DimDate ORDER BY DateValue DESC LIMIT 1)"
    cases = {
        "invalid_prospect": (
            [
                f"""UPDATE Prospect SET Country = 'bad', SK_RecordDateID = {early_date_key}
                    WHERE rowid = (SELECT min(rowid) FROM Prospect WHERE BatchID > 1)"""
            ],
            ["Prospect Country", "Prospect SK_UpdateDateID", "Prospect SK_RecordDateID"],
        ),
        "invalid_trade": (
            [
                "INSERT INTO DimTrade SELECT * FROM DimTrade WHERE rowid = 0",
                f"""UPDATE DimTrade SET Status = 'bad', Type = 'bad',
                        SK_CreateDateID = {late_date_key}, SK_CloseDateID = {late_date_key}
                    WHERE rowid = 0""",
            ],
            ["DimTrade distinct keys", "DimTrade Status", "DimTrade Type", "DimTrade date check"],
        ),
        "invalid_financial": (
            [
                """UPDATE Financial SET FI_YEAR = 1900, FI_QTR = 5, FI_BASIC_EPS = 9999
                   WHERE rowid = (SELECT min(rowid) FROM Financial WHERE FI_OUT_BASIC <> 0)"""
            ],
            ["Financial FI_YEAR", "Financial FI_QTR", "Financial FI_QTR_START_DATE", "Financial EPS"],
        ),
        "invalid_fact_dates_and_prices": (
            [
                f"""UPDATE FactWatches SET SK_DateID_DatePlaced = {late_date_key},
                        SK_DateID_DateRemoved = NULL WHERE rowid = 0""",
                f"""UPDATE FactMarketHistory SET SK_DateID = {late_date_key},
                        DayHigh = ClosePrice - 1 WHERE rowid = 0""",
                f"UPDATE FactHoldings SET SK_DateID = {late_date_key} WHERE rowid = 0",
                f"UPDATE FactCashBalances SET SK_DateID = {late_date_key} WHERE rowid = 0",
            ],
            [
                "FactWatches date check",
                "FactMarketHistory SK_DateID",
                "FactMarketHistory relative dates",
                "FactHoldings SK_DateID",
                "FactCashBalances SK_DateID",
            ],
        ),
    }
    return cases


def history_cases() -> dict[str, tuple[list[str], list[str]]]:
    cases = {}
    for dimension in ("Account", "Customer", "Security", "Company"):
        table, key = f"Dim{dimension}", f"SK_{dimension}ID"
        history = [
            f"INSERT INTO {table} SELECT * FROM {table} WHERE rowid = 0",
            f"""UPDATE {table} SET IsCurrent = 0, EffectiveDate = DATE '1900-01-01'
                WHERE rowid = (SELECT min(rowid) FROM {table} WHERE rowid <> 0 AND EndDate = DATE '9999-12-31')""",
            f"""INSERT INTO {table} SELECT * REPLACE ((SELECT max({key}) + 1 FROM {table}) AS {key})
                FROM {table} WHERE EffectiveDate = DATE '1900-01-01'""",
        ]
        targets = ["distinct keys", "Overlap", "consolidation", "EffectiveDate"]
        if dimension != "Company":
            targets.append("IsCurrent")
        if dimension in ("Security", "Company"):
            identity = "Symbol" if dimension == "Security" else "CompanyID"
            history.append(
                f"""UPDATE {table} SET EndDate = DATE '1901-01-01', IsCurrent = 1
                    WHERE {identity} IN (SELECT {identity} FROM {table} WHERE EffectiveDate = DATE '1900-01-01')"""
            )
            targets.append("End of Time")
            if dimension == "Security":
                targets.append("EndDate")
        history.append(f"UPDATE {table} SET EndDate = EffectiveDate WHERE rowid = 0")
        cases[f"invalid_{dimension.lower()}_history"] = (history, [f"{table} {name}" for name in targets])
    return cases


def join_key_cases() -> dict[str, tuple[list[str], list[str]]]:
    checks = {
        "DimTrade": ("Broker", "Company", "Security", "Customer", "Account"),
        "FactCashBalances": ("Customer", "Account"),
        "FactHoldings": ("Customer", "Account", "Company", "Security"),
        "FactMarketHistory": ("Company", "Security"),
        "FactWatches": ("Customer", "Security"),
    }
    targets = [f"{table} SK_{dimension}ID" for table, dimensions in checks.items() for dimension in dimensions]
    keys = (
        ("Audit", "BatchID"),
        ("DimTrade", "SK_CreateDateID"),
        ("DimTrade", "SK_CloseDateID"),
        ("FactCashBalances", "SK_DateID"),
        ("FactHoldings", "SK_DateID"),
        ("FactMarketHistory", "SK_DateID"),
        ("FactWatches", "SK_DateID_DatePlaced"),
        ("FactWatches", "SK_DateID_DateRemoved"),
        ("Prospect", "SK_RecordDateID"),
    )
    duplicates = []
    for dimension in ("Account", "Broker", "Company", "Customer", "Security"):
        referenced = " UNION ".join(
            f"SELECT SK_{dimension}ID FROM {table} WHERE rowid = 0"
            for table, dimensions in checks.items()
            if dimension in dimensions
        )
        duplicates.append(
            f"INSERT INTO Dim{dimension} SELECT * FROM Dim{dimension} WHERE SK_{dimension}ID IN ({referenced})"
        )
    return {
        "null_join_keys": ([f"UPDATE {table} SET {key} = NULL WHERE rowid = 0" for table, key in keys], targets),
        "duplicate_join_matches": (duplicates, targets),
    }


def targeted_broken_cases() -> dict[str, tuple[list[str], list[str]]]:
    return {**message_cases(), **attribute_cases(), **fact_cases(), **history_cases(), **join_key_cases()}


def broken_warehouse_cases() -> dict[str, list[str]]:
    cases = {
        "empty": [f"DELETE FROM {quote(schema['name'])}" for schema in CORE_TABLES.values()],
        "batch1_only": [
            f"DELETE FROM {quote(schema['name'])} WHERE {quote('BatchID')} > 1"
            for schema in CORE_TABLES.values()
            if any(column["name"] == "BatchID" for column in schema["columns"])
        ],
    }
    for schema in CORE_TABLES.values():
        if schema["name"].startswith("Dim"):
            cases[f"truncated_{schema['name']}"] = [f"DELETE FROM {quote(schema['name'])}"]
    return cases


def build_broken_warehouses(
    base: Path, scratch: Path, mutations: Mapping[str, list[str]]
) -> Iterator[tuple[str, Path]]:
    for case, statements in mutations.items():
        path = scratch / f"{case}.duckdb"
        shutil.copyfile(base, path)
        connection = duckdb.connect(str(path))
        try:
            for statement in statements:
                connection.execute(statement)
        finally:
            connection.close()
        yield case, path
        path.unlink()


def target_pieces(targeted: Mapping[str, tuple[list[str], list[str]]]) -> dict[str, list[AuditPiece]]:
    original_pieces = audit_pieces(audit_sql(()))
    targets_by_case: dict[str, list[AuditPiece]] = {}
    for case, (_, targets) in targeted.items():
        targets_by_case[case] = case_targets = []
        for target in targets:
            matches = [piece for piece in original_pieces if piece.test == target]
            if len(matches) != 1:
                raise ConfigError(f"{case}: expected one original audit piece for {target!r}, found {len(matches)}")
            case_targets.append(matches[0])
    return targets_by_case


def clean_failure_keys(
    clean: Mapping[tuple[str, str, str], list[str]], targets_by_case: Mapping[str, list[AuditPiece]]
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    failures = {key for key, rows in clean.items() if any(result != "OK" for result in rows)}
    not_clean = sorted(
        {
            piece.label
            for targets in targets_by_case.values()
            for piece in targets
            if any(piece.matches(*key) for key in failures)
        }
    )
    if not_clean:
        raise ConfigError(f"Target audit pieces already fail on the unmodified export: {'; '.join(not_clean)}")
    return clean.keys() - failures, failures


def outcome_differences(case: str, original: Mapping, modified: Mapping) -> list[dict]:
    return [
        {
            "case": case,
            "test": key[0],
            "batch": key[1],
            "description": key[2],
            "original": ",".join(original.get(key, [AUDIT_ABSENT])),
            "modified": ",".join(modified.get(key, [AUDIT_ABSENT])),
        }
        for key in sorted(set(original) | set(modified))
        if original.get(key) != modified.get(key)
    ]


def render_matrix_report(
    modifications: Sequence[str],
    pieces: Mapping[AuditPiece, list[str]],
    failing_pieces: Mapping[AuditPiece, set[str]],
    cases: list[dict],
    disagreements: list[dict],
    missing_targets: Mapping[str, list[str]],
    skipped: list[str],
) -> tuple[list[str], list | None, list[dict]]:
    lines = []
    for row in disagreements:
        lines.append(
            f"DISAGREEMENT {row['case']} {row['test']} batch {row['batch']} ({row['description']}): "
            f"original={row['original']} modified={row['modified']}"
        )
    report = [
        {
            "piece": piece.label,
            "modified_by": pieces[piece],
            "failed_in": sorted(failing_pieces[piece]),
        }
        for piece in sorted(pieces, key=lambda item: item.index)
    ]
    for case, missing in missing_targets.items():
        lines.extend(f"MISSING TARGET {case}: no original OK-to-failure transition for {piece}" for piece in missing)
    result = f"RESULT: {len(cases)} cases audited, {len(disagreements)} original-versus-modified disagreements"
    if disagreements:
        lines.append(f"{result}; incomplete matrix, skipped: {', '.join(skipped) or 'none'}")
        return lines, None, report
    unexercised = [entry for entry in report if not entry["failed_in"]]
    for name in audit_profile(modifications).appendix_modifications:
        touched = [entry for entry in report if name in entry["modified_by"]]
        lines.append(
            f"modification {name}: {len(touched)} modified audit pieces, "
            f"{sum(bool(entry['failed_in']) for entry in touched)} failed in a broken warehouse, "
            f"{sum(not entry['failed_in'] for entry in touched)} never exercised"
        )
    for entry in unexercised:
        lines.append(f"UNEXERCISED ({','.join(entry['modified_by'])}): {entry['piece']}")
    lines.append(f"{result}, {len(unexercised)} of {len(report)} modified pieces never exercised")
    return lines, [entry["piece"] for entry in unexercised], report


def run_broken_matrix(
    export: Path,
    modifications: Sequence[str],
    memory_limit: str | None,
    baseline: Sequence[str] = (),
    execute_on: str | None = None,
    options: Mapping[str, str] | None = None,
) -> tuple[list[str], int, dict]:
    pieces = modified_pieces(modifications, baseline)
    targeted = targeted_broken_cases()
    targets_by_case = target_pieces(targeted)
    mutations = broken_warehouse_cases()
    mutations.update({case: statements for case, (statements, _) in targeted.items()})
    failing_pieces: dict[AuditPiece, set[str]] = {piece: set() for piece in audit_pieces(audit_sql(()))}
    cases, disagreements = [], []
    missing_targets: dict[str, list[str]] = {}
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        copied = scratch / "export"
        shutil.copytree(export, copied)
        base = load_export(copied, scratch / "base.duckdb")
        run = (
            engine_audit(execute_on, options or {}, scratch)
            if execute_on
            else lambda path, names: run_official_audit(path, memory_limit, names)
        )
        clean = audit_outcomes(run(base, tuple(baseline)))
        clean_passes, clean_failures = clean_failure_keys(clean, targets_by_case)
        for case, path in build_broken_warehouses(base, scratch, mutations):
            original = audit_outcomes(run(path, tuple(baseline)))
            modified = audit_outcomes(run(path, tuple(modifications)))
            differing = outcome_differences(case, original, modified)
            for key, results in original.items():
                if key in clean_passes and any(result != "OK" for result in results):
                    for piece in failing_pieces:
                        if piece.matches(*key):
                            failing_pieces[piece].add(case)
            if missing := [piece.label for piece in targets_by_case.get(case, ()) if case not in failing_pieces[piece]]:
                missing_targets[case] = missing
            disagreements.extend(differing)
            not_ok = sum(result != "OK" for results in original.values() for result in results)
            rows = sum(len(results) for results in original.values())
            cases.append({"case": case, "rows": rows, "original_not_ok": not_ok, "differ": len(differing)})
            if differing:
                break
    skipped = list(mutations)[len(cases) :]
    lines, unexercised, report = render_matrix_report(
        changed_names(modifications, baseline), pieces, failing_pieces, cases, disagreements, missing_targets, skipped
    )
    case_lines = [
        f"case {entry['case']}: {entry['rows']} audit rows, {entry['original_not_ok']} not OK originally, "
        f"{entry['differ']} differ"
        for entry in cases
    ]
    proof = {
        "modifications": list(modifications),
        "baseline": list(baseline),
        "executed_on": execute_on or "duckdb",
        "cases": cases,
        "disagreements": disagreements,
        "pieces": report,
        "unexercised": unexercised,
        "complete": not disagreements and not missing_targets,
        "skipped_cases": skipped,
        "missing_targets": missing_targets,
        "preexisting_failures": [
            {"test": test, "batch": batch, "description": description}
            for test, batch, description in sorted(clean_failures)
        ],
    }
    header = f"audit modifications: {','.join(modifications)}"
    if execute_on:
        header = f"{header}\nexecuted on {execute_on} against: {','.join(baseline) or 'the official audit'}"
    return [header, *case_lines, *lines], len(disagreements) + sum(map(len, missing_targets.values())), proof


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare two TPC-DI warehouses built from one staging manifest; the right-hand side may be a "
        "DuckDB database or a BENCHBOX_TPCDI_WAREHOUSE_EXPORT directory"
    )
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path, nargs="?")
    parser.add_argument("--expected", type=Path, help="Override expected differences (default: none for exports)")
    parser.add_argument("--departures", type=Path, default=DEFAULT_DEPARTURES)
    parser.add_argument("--left-name", default="benchbox")
    parser.add_argument("--right-name", default="duckdb-implementation")
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--audit-modifications", type=lambda text: [item for item in text.split(",") if item])
    parser.add_argument("--audit-platform", help="Use the audit modifications a platform's profile approves")
    parser.add_argument(
        "--broken-matrix",
        action="store_true",
        help="Compare original and modified audit outcomes on broken warehouses built from the export directory given",
    )
    parser.add_argument(
        "--execute-on",
        metavar="PLATFORM",
        help="Run both audits of the broken-warehouse matrix on a platform, through its own hooks and dialect",
    )
    parser.add_argument(
        "--baseline-modifications",
        type=lambda text: [item for item in text.split(",") if item],
        default=[],
        help="Compare against the audit with these modifications instead of the official audit",
    )
    parser.add_argument("--platform-option", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--memory-limit")
    parser.add_argument("--json", type=Path)
    arguments = parser.parse_args(argv)
    if arguments.audit_platform:
        if arguments.audit_modifications:
            parser.error("give --audit-platform or --audit-modifications, not both")
        profile = profile_for(arguments.audit_platform)
        if profile is None or not profile.appendix_modifications:
            parser.error(f"{arguments.audit_platform}: no approved audit modifications")
        split = [SPLIT_AUDIT_MODIFICATION] if profile.split_audit else []
        arguments.audit_modifications = [*profile.appendix_modifications, *split]
    if arguments.audit_only == (arguments.right is not None):
        parser.error("give one database with --audit-only, or two databases without it")
    if arguments.audit_modifications and not arguments.audit_only:
        parser.error("--audit-modifications needs --audit-only")
    if arguments.broken_matrix and not arguments.audit_modifications:
        parser.error("--broken-matrix needs --audit-modifications or --audit-platform")
    if (arguments.execute_on or arguments.baseline_modifications) and not arguments.broken_matrix:
        parser.error("--execute-on and --baseline-modifications need --broken-matrix")
    return arguments


def run_audit_only(arguments: argparse.Namespace) -> int:
    if arguments.broken_matrix:
        return run_matrix(arguments)
    if not arguments.left.is_dir():
        return run_database_audit(arguments)
    with tempfile.TemporaryDirectory() as scratch:
        try:
            arguments.left = load_export(arguments.left, Path(scratch) / "export.duckdb")
        except (ConfigError, ValueError, OSError, duckdb.Error) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        return run_database_audit(arguments)


def run_database_audit(arguments: argparse.Namespace) -> int:
    if arguments.audit_modifications:
        return run_modified_audit(arguments)
    rows = run_official_audit(arguments.left, arguments.memory_limit)
    text, failed = render_audit(rows)
    print(text)
    if arguments.json:
        outcomes = [
            {"test": test, "batch": batch, "description": description, "results": results}
            for (test, batch, description), results in sorted(audit_outcomes(rows).items())
        ]
        arguments.json.write_text(json.dumps(outcomes, indent=2), encoding="utf-8")
    return 1 if failed else 0


def refuse_noop_modifications(modifications: Sequence[str]) -> int:
    noop = noop_modifications(modifications)
    for name in noop:
        print(f"error: modification {name} leaves the rendered audit unchanged when applied alone", file=sys.stderr)
    return 1 if noop else 0


def run_matrix(arguments: argparse.Namespace) -> int:
    modifications = tuple(arguments.audit_modifications)
    try:
        if refused := refuse_noop_modifications(modifications):
            return refused
        verify_export_manifest(arguments.left)
        lines, failures, proof = run_broken_matrix(
            arguments.left,
            modifications,
            arguments.memory_limit,
            tuple(arguments.baseline_modifications),
            arguments.execute_on,
            dict(option.split("=", 1) for option in arguments.platform_option),
        )
    except (ConfigError, ValueError, SQLTranslationError, OSError, duckdb.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    if arguments.json:
        arguments.json.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return 1 if failures else 0


def run_modified_audit(arguments: argparse.Namespace) -> int:
    modifications = tuple(arguments.audit_modifications)
    try:
        if refused := refuse_noop_modifications(modifications):
            return refused
        original = audit_sql_sha256(())
        modified = audit_sql_sha256(modifications)
        original_rows = run_official_audit(arguments.left, arguments.memory_limit)
        modified_rows = run_official_audit(arguments.left, arguments.memory_limit, modifications)
    except (ValueError, SQLTranslationError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    text, differing, proof = render_audit_proof(original_rows, modified_rows, original, modified, modifications)
    print(text)
    if arguments.json:
        arguments.json.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return 1 if differing else 0


def run_comparison(arguments: argparse.Namespace) -> int:
    right = arguments.right
    raw_export = right.is_dir()
    expected = arguments.expected or (None if raw_export else DEFAULT_EXPECTED)
    try:
        entries = load_expected(expected, arguments.departures) if expected is not None else []
        with tempfile.TemporaryDirectory() as scratch:
            report = compare(
                arguments.left,
                load_export(right, Path(scratch) / "export.duckdb") if raw_export else right,
                entries,
                arguments.left_name,
                arguments.right_name,
                partial(run_official_audit, memory_limit=arguments.memory_limit) if arguments.audit else None,
                export_scope() if raw_export else None,
                raw_export=raw_export,
            )
    except (ConfigError, OSError, duckdb.Error, yaml.YAMLError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(render(report))
    if arguments.json:
        arguments.json.write_text(json.dumps(asdict(report), indent=2, default=str), encoding="utf-8")
    return 1 if report.unaccepted() else 0


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    return run_audit_only(arguments) if arguments.audit_only else run_comparison(arguments)


if __name__ == "__main__":
    sys.exit(main())
