# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.

import hashlib
import logging
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from functools import cache
from typing import Any, Callable, Literal

_SELECT_TRANSFORMS_MARKER = "_benchbox_select_transforms"


def _install_select_transforms(generator: type, steps: tuple[str, ...]) -> None:
    if generator.__dict__.get(_SELECT_TRANSFORMS_MARKER) == steps:
        return
    from benchbox._vendor.sqlglot import exp, generator as sqlglot_generator, transforms

    generator.TRANSFORMS[exp.Select] = transforms.preprocess([getattr(transforms, step) for step in steps])
    sqlglot_generator._DISPATCH_CACHE.pop(generator, None)
    setattr(generator, _SELECT_TRANSFORMS_MARKER, steps)


_KEEP_FULL_OUTER_JOIN_STEPS = (
    "eliminate_distinct_on",
    "eliminate_semi_and_anti_joins",
    "eliminate_qualify",
    "unnest_generate_date_array_using_recursive_cte",
)
_DORIS_STEPS = ("eliminate_window_clause", *_KEEP_FULL_OUTER_JOIN_STEPS)
_STARROCKS_STEPS = (
    "eliminate_window_clause",
    "eliminate_distinct_on",
    "eliminate_qualify",
    "unnest_generate_date_array_using_recursive_cte",
)


def _keep_full_outer_join(dialect: str) -> None:
    if dialect == "doris":
        from benchbox._vendor.sqlglot.generators.doris import DorisGenerator

        _install_select_transforms(DorisGenerator, _DORIS_STEPS)
    else:
        from benchbox._vendor.sqlglot.generators.singlestore import SingleStoreGenerator

        _install_select_transforms(SingleStoreGenerator, _KEEP_FULL_OUTER_JOIN_STEPS)


def _eliminate_starrocks_qualify() -> None:
    from benchbox._vendor.sqlglot.generators.starrocks import StarRocksGenerator

    _install_select_transforms(StarRocksGenerator, _STARROCKS_STEPS)


def _prepare_starrocks_expression(expression):
    _eliminate_starrocks_qualify()
    return apply_rewrite("date_column_integer_arithmetic", expression, "starrocks", suffix="_date", copy=False)


SCHEMA_DDL_SCOPE = "schema_ddl"
WORKLOAD_QUERY_SCOPE = "workload_query"

QUALIFY_ELIMINATING_DIALECTS = frozenset(
    {
        "athena",
        "datafusion",
        "doris",
        "dune",
        "fabric",
        "greenplum",
        "hive",
        "materialize",
        "mysql",
        "netezza",
        "oracle",
        "postgres",
        "presto",
        "questdb",
        "risingwave",
        "singlestore",
        "spark",
        "spark2",
        "sqlite",
        "starrocks",
        "trino",
        "tsql",
        "vertica",
    }
)

ROLLUP_EMPTY_INPUT_ROW_STRATEGIES = {"clickhouse": "grouping_sets", "spark": "join", "singlestore": "union"}


def _restore_rollup_row(expression, tgt: str):
    strategy = ROLLUP_EMPTY_INPUT_ROW_STRATEGIES.get(tgt)
    if strategy is None:
        return expression
    return apply_rewrite("rollup_empty_input_row", expression, tgt, strategy=strategy, copy=False)


NO_IDENTIFY_DIALECTS = frozenset(
    {"clickhouse", "postgres", "snowflake", "exasol", "questdb", "netezza", "greenplum", "vertica", "datafusion"}
)


def _resolve_translation_scope(scope: str | None) -> str:
    if scope is None:
        return WORKLOAD_QUERY_SCOPE
    if scope not in (SCHEMA_DDL_SCOPE, WORKLOAD_QUERY_SCOPE):
        raise ValueError(f"Unknown SQL translation scope: {scope!r}")
    return scope


def _fingerprint_sql(sql: str) -> str:
    normalized: list[str] = []
    quote: str | None = None
    pending_space = False
    index = 0
    while index < len(sql):
        char = sql[index]
        if quote is not None:
            normalized.append(char)
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    normalized.append(sql[index + 1])
                    index += 1
                else:
                    quote = None
            index += 1
            continue
        if char in "'\"`":
            if pending_space and normalized:
                normalized.append(" ")
            pending_space = False
            normalized.append(char)
            quote = char
        elif char == "[":
            if pending_space and normalized:
                normalized.append(" ")
            pending_space = False
            normalized.append(char)
            quote = "]"
        elif char.isspace():
            pending_space = True
        else:
            if pending_space and normalized:
                normalized.append(" ")
            pending_space = False
            normalized.append(char)
        index += 1
    return hashlib.sha1("".join(normalized).strip().encode()).hexdigest()


def translation_collection_active() -> bool:
    return _SQL_TRANSLATION_OUTCOMES.get() is not None


PRESTO_FAMILY_DIALECTS = frozenset({"presto", "trino", "athena"})
BACKSLASH_GROUP_REFERENCE_DIALECTS = frozenset({"clickhouse", "duckdb", "postgres", "netezza"})


@dataclass(frozen=True)
class SchemaColumns:
    dates: frozenset[str] = frozenset()
    timestamps: frozenset[str] = frozenset()
    tables: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class SqlTranslationOutcome:
    source_dialect: str
    target_dialect: str
    translator: str
    status: str
    strict_mode: bool
    normalized_source_dialect: str | None = None
    normalized_target_dialect: str | None = None
    warning_category: str | None = None
    error_category: str | None = None
    message: str | None = None
    scope: str | None = None
    query_fingerprint: str | None = None
    sqlite_version: str | None = None

    def __post_init__(self) -> None:
        _resolve_translation_scope(self.scope)

    def to_dict(self) -> dict[str, object]:
        return {key: value for key, value in asdict(self).items() if value is not None and key != "query_fingerprint"}


SQLITE_VERSION_UNSUPPORTED_MARKER = "SQLite 3.46"
SQLITE_VERSION_UNSUPPORTED_CATEGORY = "sqlite_version_unsupported"


SQLITE_TIME_DROPPING_INTERVAL_MARKER = "SQLite DATE() may discard the time in interval arithmetic"
SQLITE_TIME_DROPPING_INTERVAL_CATEGORY = "sqlite_time_dropping_interval"


class SqliteUnsafeTranslationError(ValueError):
    category = "translation_failed"


class SqliteVersionUnsupportedError(SqliteUnsafeTranslationError):
    category = SQLITE_VERSION_UNSUPPORTED_CATEGORY


class SqliteTimeDroppingIntervalError(SqliteUnsafeTranslationError):
    category = SQLITE_TIME_DROPPING_INTERVAL_CATEGORY


def sqlite_engine_version() -> str:
    return sqlite3.sqlite_version


@cache
def _sqlite_generation_dialect(version: str):
    from benchbox._vendor.sqlglot.dialects.dialect import Dialect

    return Dialect.get_or_raise(f"sqlite, version={version}")


def _version_blocking_messages(messages: Iterable[str]) -> list[str]:
    return [message for message in messages if SQLITE_VERSION_UNSUPPORTED_MARKER in message]


def _time_dropping_interval_messages(messages: Iterable[str]) -> list[str]:
    return [message for message in messages if SQLITE_TIME_DROPPING_INTERVAL_MARKER in message]


def _raise_on_unsafe_sqlite_messages(messages: Iterable[str], version: str) -> None:
    messages = list(messages)
    if blocking := _version_blocking_messages(messages):
        raise SqliteVersionUnsupportedError(f"{blocking[0]} (targeting SQLite {version})")
    if time_dropping := _time_dropping_interval_messages(messages):
        raise SqliteTimeDroppingIntervalError(time_dropping[0])


def _recording_sqlite_dialect(version: str):
    from benchbox._vendor.sqlglot.dialects.dialect import Dialect

    dialect = Dialect.get_or_raise(f"sqlite, version={version}")
    generators: list = []
    build = dialect.generator

    def generator(**options):
        built = build(**options)
        generators.append(built)
        return built

    dialect.generator = generator
    return dialect, generators


def _generate_sql(expression, dialect: str, sqlite_version: str | None = None, **options) -> str:
    if dialect != "sqlite":
        return expression.sql(dialect=dialect, **options)
    version = sqlite_version or sqlite_engine_version()
    generator = _sqlite_generation_dialect(version).generator(**options)
    sql = generator.generate(expression)
    _raise_on_unsafe_sqlite_messages(generator.unsupported_messages, version)
    return sql


class SQLTranslationError(RuntimeError):
    def __init__(self, message: str, outcome: SqlTranslationOutcome):
        super().__init__(message)
        self.outcome = outcome


_SQL_TRANSLATION_STRICT: ContextVar[bool] = ContextVar("benchbox_sql_translation_strict", default=False)
_SQL_TRANSLATION_OUTCOMES: ContextVar[list[SqlTranslationOutcome] | None] = ContextVar(
    "benchbox_sql_translation_outcomes",
    default=None,
)


@contextmanager
def sql_translation_context(strict: bool = False) -> Iterator[list[SqlTranslationOutcome]]:
    outcomes: list[SqlTranslationOutcome] = []
    strict_token = _SQL_TRANSLATION_STRICT.set(strict)
    outcomes_token = _SQL_TRANSLATION_OUTCOMES.set(outcomes)
    try:
        yield outcomes
    finally:
        _SQL_TRANSLATION_OUTCOMES.reset(outcomes_token)
        _SQL_TRANSLATION_STRICT.reset(strict_token)


def current_sql_translation_strict_mode() -> bool:
    return _SQL_TRANSLATION_STRICT.get()


def record_sql_translation_outcome(outcome: SqlTranslationOutcome) -> None:
    outcomes = _SQL_TRANSLATION_OUTCOMES.get()
    if outcomes is not None:
        outcomes.append(outcome)


def bundled_sqlglot_runtime_identity() -> dict[str, str] | None:
    try:
        from benchbox._vendor import _runtime_pin as pin

        identity = {
            "distribution": pin["distribution"],
            "version": pin["version"],
            "fork_sha": pin["fork_sha"],
            "upstream_sha": pin["upstream_sha"],
            "wheel_sha256": pin["sha256"],
        }
    except (ImportError, KeyError):
        return None
    return identity


def summarize_sql_translation_outcomes(
    outcomes: Sequence[SqlTranslationOutcome],
    *,
    strict_mode: bool | None = None,
) -> dict[str, object] | None:
    if not outcomes:
        return None

    counts = Counter(outcome.status for outcome in outcomes)
    if counts.get("failed"):
        status = "failed"
    elif counts.get("fallback"):
        status = "fallback"
    else:
        status = "success"

    grouped: dict[tuple[object, ...], dict[str, object]] = {}
    group_fingerprints: dict[tuple[object, ...], set[str]] = {}
    for outcome in outcomes:
        scope = _resolve_translation_scope(outcome.scope)
        key = (
            scope,
            outcome.source_dialect,
            outcome.target_dialect,
            outcome.normalized_source_dialect,
            outcome.normalized_target_dialect,
            outcome.translator,
            outcome.status,
            outcome.warning_category,
            outcome.error_category,
            outcome.strict_mode,
            outcome.sqlite_version,
        )
        entry = grouped.get(key)
        if entry is None:
            entry = outcome.to_dict()
            entry["scope"] = scope
            if outcome.normalized_source_dialect is not None:
                entry["parser_grammar"] = outcome.normalized_source_dialect
            entry["count"] = 0
            grouped[key] = entry
            group_fingerprints[key] = set()
        entry["count"] = int(entry["count"]) + 1
        entry["calls"] = entry["count"]
        if outcome.query_fingerprint is not None:
            group_fingerprints[key].add(outcome.query_fingerprint)
    for key, entry in grouped.items():
        if group_fingerprints[key]:
            entry["unique_queries"] = len(group_fingerprints[key])

    warning_categories = sorted({outcome.warning_category for outcome in outcomes if outcome.warning_category})
    error_categories = sorted({outcome.error_category for outcome in outcomes if outcome.error_category})
    workload_fingerprints = {
        outcome.query_fingerprint
        for outcome in outcomes
        if _resolve_translation_scope(outcome.scope) == WORKLOAD_QUERY_SCOPE and outcome.query_fingerprint is not None
    }
    schema_fingerprints = {
        outcome.query_fingerprint
        for outcome in outcomes
        if _resolve_translation_scope(outcome.scope) == SCHEMA_DDL_SCOPE and outcome.query_fingerprint is not None
    }

    summary: dict[str, object] = {
        "status": status,
        "strict_mode": bool(strict_mode) if strict_mode is not None else any(o.strict_mode for o in outcomes),
        "attempt_count": len(outcomes),
        "success_count": counts.get("success", 0),
        "fallback_count": counts.get("fallback", 0),
        "failed_count": counts.get("failed", 0),
        "total_transpilation_calls": len(outcomes),
        "translators": sorted({outcome.translator for outcome in outcomes if outcome.translator}),
        "source_dialects": sorted({outcome.source_dialect for outcome in outcomes if outcome.source_dialect}),
        "target_dialects": sorted({outcome.target_dialect for outcome in outcomes if outcome.target_dialect}),
        "outcomes": sorted(
            grouped.values(),
            key=lambda item: (
                str(item.get("status", "")),
                str(item.get("source_dialect", "")),
                str(item.get("target_dialect", "")),
                str(item.get("warning_category", "")),
                str(item.get("error_category", "")),
                str(item.get("scope", "")),
            ),
        ),
    }
    runtime = bundled_sqlglot_runtime_identity()
    if runtime is not None:
        summary["runtime"] = runtime
    if workload_fingerprints:
        summary["unique_queries_translated"] = len(workload_fingerprints)
    if schema_fingerprints:
        summary["schema_statements_translated"] = len(schema_fingerprints)
    if warning_categories:
        summary["warning_categories"] = warning_categories
    if error_categories:
        summary["error_categories"] = error_categories
    return summary


class UnknownSqlDialectError(ValueError):
    pass


GENERIC_DIALECT_ALIASES: dict[str, str] = {"ansi": "postgres", "standard": "postgres"}


def resolve_sql_dialect(platform_or_dialect: str) -> str:
    from benchbox._vendor.sqlglot.dialects import DIALECT_MODULE_NAMES
    from benchbox._vendor.sqlglot.dialects.dialect import Dialect
    from benchbox.core.platform_manifest import get_platform_sql_dialect

    key = (platform_or_dialect or "").strip().lower().replace("-", "_")
    resolved = GENERIC_DIALECT_ALIASES.get(key) or get_platform_sql_dialect(key) or key
    if resolved not in DIALECT_MODULE_NAMES or Dialect.get(resolved) is None:
        raise UnknownSqlDialectError(
            f"No fork SQL dialect for {platform_or_dialect!r}; declare capabilities.sql_dialect for the platform in "
            "the platform manifest"
        )
    return resolved


_WORDS_BEFORE_AN_OPERAND = frozenset(
    [
        "all",
        "and",
        "any",
        "between",
        "by",
        "case",
        "distinct",
        "else",
        "escape",
        "having",
        "ilike",
        "in",
        "is",
        "like",
        "limit",
        "not",
        "offset",
        "on",
        "or",
        "select",
        "then",
        "when",
        "where",
    ]
)


def order_by_has_unary_plus(sql: str, source_dialect: str) -> bool:
    from benchbox._vendor import sqlglot

    kinds = sqlglot.TokenType
    previous = None
    ordered = False
    for token in sqlglot.Dialect.get_or_raise(resolve_sql_dialect(source_dialect)).tokenize(sql):
        if ordered and token.token_type == kinds.PLUS:
            text = previous.text.lower()
            quoted = previous.token_type == kinds.IDENTIFIER or previous.token_type.name.endswith("STRING")
            closing = previous.token_type in (kinds.R_PAREN, kinds.R_BRACKET, kinds.R_BRACE)
            word = text[-1:].isalnum() or text.endswith("_")
            if not (quoted or closing or (word and text not in _WORDS_BEFORE_AN_OPERAND and text != "order by")):
                return True
        ordered = ordered or token.token_type == kinds.ORDER_BY
        previous = token
    return False


def split_sql_statements(sql: str, source_dialect: str) -> list[str]:
    resolved = resolve_sql_dialect(source_dialect)
    try:
        from benchbox._vendor import sqlglot

        tokens = sqlglot.Dialect.get_or_raise(resolved).tokenize(sql)
    except Exception:
        return [sql]

    statements: list[str] = []
    statement_start = 0
    for token in tokens:
        if token.token_type == sqlglot.TokenType.SEMICOLON:
            statements.append(sql[statement_start : token.start])
            statement_start = token.end + 1
    statements.append(sql[statement_start:])
    non_empty = [statement.strip() for statement in statements if statement.strip()]
    return non_empty or [sql]


def mask_literals_and_comments(sql: str, dialect: str) -> str:
    from benchbox._vendor import sqlglot

    masked = [" "] * len(sql)
    try:
        parser_dialect = sqlglot.Dialect.get_or_raise(resolve_sql_dialect(dialect))
        tokens = parser_dialect.tokenize(sql)
    except sqlglot.errors.TokenError:
        return "".join(masked)
    command_end: int | None = None
    for token in tokens:
        if command_end is not None and token.token_type == sqlglot.TokenType.STRING:
            arguments = slice(command_end, token.end + 1)
            masked[arguments] = mask_literals_and_comments(sql[arguments], dialect)
        else:
            span = slice(token.start, token.end + 1)
            text = sql[span]
            is_literal = token.token_type.name.endswith("STRING") or text.startswith('"')
            masked[span] = "'" * len(text) if is_literal else text
        command_end = token.end + 1 if token.token_type in parser_dialect.tokenizer_class.COMMANDS else None
    return "".join(masked)


def replace_outside_literals(
    pattern: re.Pattern[str], replacement: str | Callable[[re.Match[str]], str], sql: str, dialect: str
) -> str:
    match = pattern.search(sql)
    if match is None:
        return sql
    masked = mask_literals_and_comments(sql, dialect)
    parts: list[str] = []
    copied = 0
    while match is not None:
        start, resume = match.start(), match.end()
        if masked[start] == sql[start]:
            parts.append(sql[copied:start])
            parts.append(match.expand(replacement) if isinstance(replacement, str) else replacement(match))
            copied = resume
        else:
            resume = start + 1
        match = pattern.search(sql, resume)
    parts.append(sql[copied:])
    return "".join(parts)


@dataclass(frozen=True)
class UnionProjection:
    sql: str
    literal: str | None
    is_null: bool
    first_literal: str | None


@dataclass(frozen=True)
class UnionBranch:
    sql: str
    projections: tuple[UnionProjection, ...]


def union_branches(sql: str, dialect: str) -> list[UnionBranch]:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    resolved = resolve_sql_dialect(dialect)
    union = next(sqlglot.parse_one(sql, read=resolved).find_all(exp.Union))
    branches: list[UnionBranch] = []

    def collect(node: exp.Expression) -> None:
        if isinstance(node, exp.Union):
            collect(node.left)
            collect(node.right)
            return
        projections = []
        for expression in node.expressions:
            bare = expression.unalias()
            first = bare if isinstance(bare, exp.Literal) else bare.find(exp.Literal)
            projections.append(
                UnionProjection(
                    bare.sql(resolved),
                    bare.this if isinstance(bare, exp.Literal) else None,
                    isinstance(bare, exp.Null) or (isinstance(bare, exp.Cast) and isinstance(bare.this, exp.Null)),
                    first.this if first is not None else None,
                )
            )
        branches.append(UnionBranch(node.sql(resolved), tuple(projections)))

    collect(union)
    return branches


def union_branch_texts(sql: str, dialect: str) -> list[str]:
    from benchbox._vendor import sqlglot

    token = sqlglot.TokenType
    tokens = sqlglot.tokenize(sql, read=resolve_sql_dialect(dialect))
    opening = [item.token_type for item in tokens[:4]]
    if opening != [token.SELECT, token.STAR, token.FROM, token.L_PAREN]:
        raise ValueError("expected SELECT * FROM ( ... ) around the UNION branches")
    depth = 0
    start = tokens[3].end + 1
    texts: list[str] = []
    for position, item in enumerate(tokens[3:], 3):
        if item.token_type == token.L_PAREN:
            depth += 1
        elif item.token_type == token.R_PAREN:
            depth -= 1
            if depth == 0:
                texts.append(sql[start : item.start])
                tail = [other.token_type for other in tokens[position + 1 :]]
                if tail[-1:] == [token.SEMICOLON]:
                    tail.pop()
                if tail[:1] == [token.ALIAS]:
                    tail.pop(0)
                if tail[:1] in ([token.VAR], [token.IDENTIFIER]):
                    tail.pop(0)
                recombining = {token.LIMIT, token.OFFSET, token.FETCH, token.UNION, token.EXCEPT, token.INTERSECT}
                if tail and (tail[0] != token.ORDER_BY or recombining.intersection(tail)):
                    raise ValueError("the statement filters or recombines the rows of its UNION branches")
                break
        elif depth == 1 and item.token_type in (
            token.EXCEPT,
            token.INTERSECT,
            token.ORDER_BY,
            token.LIMIT,
            token.OFFSET,
            token.FETCH,
        ):
            raise ValueError("a clause applies to the UNION as a whole, which the split would change")
        elif item.token_type == token.UNION and depth == 1:
            if tokens[position + 1].token_type in (token.ALL, token.DISTINCT):
                raise ValueError("only a plain UNION between the branches can be split")
            texts.append(sql[start : item.start])
            start = item.end + 1
    texts = [text.strip() for text in texts]
    if len(texts) != len(union_branches(sql, dialect)):
        raise ValueError("the UNION branches could not all be located in the statement text")
    return texts


def statement_variant_id(query_id: str, index: int) -> str:
    return f"{query_id}{chr(ord('a') + index)}"


def expand_multi_statement_queries(queries: Mapping[Any, Any], source_dialect: str) -> dict[Any, Any]:
    try:
        resolve_sql_dialect(source_dialect)
    except UnknownSqlDialectError:
        source_dialect = "duckdb"
    expanded: dict[Any, Any] = {}
    for query_id, sql in queries.items():
        statements = split_sql_statements(sql, source_dialect) if isinstance(sql, str) and ";" in sql else [sql]
        if len(statements) < 2:
            expanded[query_id] = sql
            continue
        for index, statement in enumerate(statements):
            expanded[statement_variant_id(str(query_id), index)] = statement
    return expanded


def translate_sql_type(type_sql: str, target_dialect: str, source_dialect: str) -> str | None:
    from benchbox._vendor.sqlglot import exp
    from benchbox._vendor.sqlglot.errors import ParseError

    try:
        built = exp.DataType.build(type_sql, dialect=resolve_sql_dialect(source_dialect))
    except ParseError:
        return None
    return built.sql(dialect=resolve_sql_dialect(target_dialect))


STATEMENT_SEPARATOR = ";\n"


def _translation_strict_mode(strict: bool | Literal["raise_unsupported"] | None) -> bool:
    if strict is None:
        return current_sql_translation_strict_mode()
    if isinstance(strict, bool):
        return strict
    if strict == "raise_unsupported":
        return True
    raise ValueError(f"Unknown SQL translation strictness: {strict!r}")


def _adapt_expression_for_target(expression, tgt: str, date_columns: Iterable[str] | None):
    if tgt == "questdb":
        from benchbox.utils.questdb_subqueries import rewrite_subqueries

        expression = rewrite_subqueries(expression)

    if tgt in QUALIFY_ELIMINATING_DIALECTS:
        expression = apply_rewrite("hoist_qualify_outer_clauses", expression, tgt, copy=False)
    if tgt == "doris":
        _keep_full_outer_join("doris")
        for doris_rewrite, doris_args in (
            ("alias_derived_tables", {}),
            ("date_column_integer_arithmetic", {"suffix": "_date"}),
            ("rollup_empty_input_row", {}),
        ):
            expression = apply_rewrite(doris_rewrite, expression, tgt, copy=False, **doris_args)
    if tgt == "singlestore":
        _keep_full_outer_join("singlestore")
    expression = _restore_rollup_row(expression, tgt)
    if tgt == "sqlite":
        expression = apply_rewrite("fold_between_literal_arithmetic", expression, tgt, copy=False)
        if date_columns:
            expression = apply_rewrite("mark_date_columns", expression, tgt, date_columns=date_columns, copy=False)
    if tgt == "starrocks":
        expression = _prepare_starrocks_expression(expression)
    return expression


def _apply_presto_family_rewrites(expression, src: str, tgt: str, schema_columns: SchemaColumns | None):
    if tgt not in PRESTO_FAMILY_DIALECTS:
        return expression
    if src in BACKSLASH_GROUP_REFERENCE_DIALECTS:
        expression = apply_rewrite("backslash_group_references_to_dollar", expression, tgt, copy=False)
    if schema_columns is None:
        return expression
    expression = apply_rewrite(
        "expand_group_by_aliases", expression, tgt, source_columns=schema_columns.tables, copy=False
    )
    return apply_rewrite(
        "mark_date_columns",
        expression,
        tgt,
        date_columns=schema_columns.dates,
        timestamp_columns=schema_columns.timestamps,
        copy=False,
    )


def translate_sql_query(
    query: str,
    target_dialect: str,
    source_dialect: str = "netezza",
    identify: bool = True,
    strict: bool | Literal["raise_unsupported"] | None = None,
    scope: str | None = None,
    date_columns: Iterable[str] | None = None,
    rewrites: Sequence[tuple[str, dict]] | None = None,
    pretty: bool = False,
    schema_columns: SchemaColumns | None = None,
) -> str:

    logger = logging.getLogger(__name__)
    src = resolve_sql_dialect(source_dialect)
    tgt = resolve_sql_dialect(target_dialect)
    strict_mode = _translation_strict_mode(strict)
    fingerprint = _fingerprint_sql(query) if translation_collection_active() else None
    sqlite_version = sqlite_engine_version() if tgt == "sqlite" else None

    try:
        from benchbox._vendor import sqlglot
    except ImportError:
        outcome = SqlTranslationOutcome(
            source_dialect=source_dialect,
            target_dialect=target_dialect,
            translator="sqlglot",
            status="failed" if strict_mode else "fallback",
            strict_mode=strict_mode,
            warning_category=None if strict_mode else "translator_unavailable",
            error_category="translator_unavailable" if strict_mode else None,
            message="SQLGlot not available",
            scope=scope,
            query_fingerprint=fingerprint,
            sqlite_version=sqlite_version,
        )
        record_sql_translation_outcome(outcome)
        if strict_mode:
            raise SQLTranslationError("SQLGlot not available for strict SQL translation", outcome) from None
        logger.warning("SQLGlot not available, returning original query")
        return query

    generation_options: dict[str, Any] = {}
    if strict == "raise_unsupported":
        from benchbox._vendor.sqlglot.errors import ErrorLevel

        generation_options["unsupported_level"] = ErrorLevel.RAISE
    try:
        should_identify = identify and (tgt not in NO_IDENTIFY_DIALECTS)
        translated_statements: list[str] = []
        for expression in sqlglot.parse(query, read=src):
            if expression is None:
                continue
            for rewrite_name, rewrite_args in rewrites or ():
                rewrite_options = {"dialect": src, "copy": False, **rewrite_args}
                expression = apply_rewrite(rewrite_name, expression, **rewrite_options)
            expression = _adapt_expression_for_target(expression, tgt, date_columns)
            expression = _apply_presto_family_rewrites(expression, src, tgt, schema_columns)
            statement_sql = _generate_sql(
                expression, tgt, sqlite_version, identify=should_identify, pretty=pretty, **generation_options
            )
            if tgt == "starrocks":
                statement_sql = _starrocks_order_by_projection_aliases(statement_sql, should_identify, pretty)
            translated_statements.append(statement_sql)
        translated = STATEMENT_SEPARATOR.join(translated_statements)

        record_sql_translation_outcome(
            SqlTranslationOutcome(
                source_dialect=source_dialect,
                target_dialect=target_dialect,
                normalized_source_dialect=src,
                normalized_target_dialect=tgt,
                translator="sqlglot",
                status="success",
                strict_mode=strict_mode,
                scope=scope,
                query_fingerprint=fingerprint,
                sqlite_version=sqlite_version,
            )
        )
        return translated

    except SqliteUnsafeTranslationError as e:
        outcome = SqlTranslationOutcome(
            source_dialect=source_dialect,
            target_dialect=target_dialect,
            normalized_source_dialect=src,
            normalized_target_dialect=tgt,
            translator="sqlglot",
            status="failed",
            strict_mode=strict_mode,
            error_category=e.category,
            message=str(e),
            scope=scope,
            query_fingerprint=fingerprint,
            sqlite_version=sqlite_version,
        )
        record_sql_translation_outcome(outcome)
        raise SQLTranslationError(
            f"SQLGlot translation failed from {source_dialect} to {target_dialect}: {e}", outcome
        ) from e
    except Exception as e:
        outcome = SqlTranslationOutcome(
            source_dialect=source_dialect,
            target_dialect=target_dialect,
            normalized_source_dialect=src,
            normalized_target_dialect=tgt,
            translator="sqlglot",
            status="failed" if strict_mode else "fallback",
            strict_mode=strict_mode,
            warning_category=None if strict_mode else "translation_failed",
            error_category="translation_failed" if strict_mode else None,
            message=str(e),
            scope=scope,
            query_fingerprint=fingerprint,
            sqlite_version=sqlite_version,
        )
        record_sql_translation_outcome(outcome)
        if strict_mode:
            raise SQLTranslationError(
                f"SQLGlot translation failed from {source_dialect} to {target_dialect}: {e}",
                outcome,
            ) from e
        logger.warning(
            f"SQLGlot translation failed from {source_dialect} to {target_dialect}: {e}. Returning original query."
        )
        return query


_STARROCKS_ORDER_BY_ALIAS_GATE = re.compile(
    r"\bORDER\s+BY\b.*\b(?:GROUPING|RANK|ROW_NUMBER|DENSE_RANK)\s*\(", re.I | re.S
)


def _starrocks_order_by_projection_aliases(sql: str, identify: bool, pretty: bool) -> str:
    if not _STARROCKS_ORDER_BY_ALIAS_GATE.search(sql):
        return sql

    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    tree = sqlglot.parse_one(sql, read="starrocks")
    changed = False
    for select in tree.find_all(exp.Select):
        order = select.args.get("order")
        if order is None:
            continue
        targets = {}
        for projection in select.expressions:
            if isinstance(projection, exp.Alias) and (
                projection.this.find(exp.Grouping) or projection.this.find(exp.Window)
            ):
                targets.setdefault(projection.this, projection.alias)
        if not targets:
            continue

        def replace(node, targets=targets):
            alias = targets.get(node)
            return exp.column(alias, quoted=True) if alias else node

        rewritten = order.transform(replace)
        if rewritten != order:
            order.replace(rewritten)
            changed = True
    if not changed:
        return sql
    return tree.sql(dialect="starrocks", identify=identify, pretty=pretty)


FORK_REWRITE_MODULES = (
    "rewrites",
    "engine_rewrites",
    "compat",
    "subqueries",
    "shapes",
    "dialect_rewrites",
    "series",
    "documents",
)


def _fork_rewrite(name: str) -> Callable[..., object]:
    import importlib
    import inspect

    if not name.startswith("_"):
        for module_name in FORK_REWRITE_MODULES:
            module = importlib.import_module(f"benchbox._vendor.sqlglot.benchbox.{module_name}")
            function = getattr(module, name, None)
            if (
                inspect.isfunction(function)
                and function.__module__ == module.__name__
                and "copy" in inspect.signature(function).parameters
            ):
                return function
    raise ValueError(f"Unknown fork rewrite: {name!r}")


def _rewrite_tree(rewrite_name: str, expression, resolved: str, **args):
    import inspect

    function = _fork_rewrite(rewrite_name)
    if rewrite_name == "add_query_settings" and resolved == "clickhouse" and expression.args.get("settings"):
        from benchbox._vendor.sqlglot import exp

        if isinstance(expression, exp.SetOperation):
            if args.pop("copy", True):
                expression = expression.copy()
            select = exp.Select(settings=expression.args["settings"])
            merged = function(select, copy=False, **args)
            expression.set("settings", merged.args["settings"])
            return expression
    if "dialect" in inspect.signature(function).parameters:
        args.setdefault("dialect", resolved)
    return function(expression, **args)


def apply_rewrite(rewrite_name: str, sql_or_expression, dialect: str, **args):
    if isinstance(sql_or_expression, str):
        return apply_rewrites(sql_or_expression, dialect, [(rewrite_name, args)], keep_unchanged=False)
    return _rewrite_tree(rewrite_name, sql_or_expression, resolve_sql_dialect(dialect), **args)


def _record_rewrite_outcome(
    dialect: str, resolved: str, strict_mode: bool, status: str, error: Exception | None = None
) -> None:
    unsafe = isinstance(error, SqliteUnsafeTranslationError)
    if unsafe:
        status = "failed"
    record_sql_translation_outcome(
        SqlTranslationOutcome(
            source_dialect=dialect,
            target_dialect=dialect,
            normalized_source_dialect=resolved,
            normalized_target_dialect=resolved,
            translator="sqlglot_rewrite",
            status=status,
            strict_mode=strict_mode,
            warning_category=None if error is None or strict_mode or unsafe else "rewrite_failed",
            error_category=error.category
            if isinstance(error, SqliteUnsafeTranslationError)
            else "rewrite_failed"
            if error is not None and strict_mode
            else None,
            message=None if error is None else str(error),
            scope=WORKLOAD_QUERY_SCOPE,
            sqlite_version=sqlite_engine_version() if resolved == "sqlite" else None,
        )
    )


def apply_rewrites(sql: str, dialect: str, rewrites: Sequence[tuple[str, dict]], *, keep_unchanged: bool = True) -> str:
    from benchbox._vendor import sqlglot

    resolved = resolve_sql_dialect(dialect)
    strict_mode = current_sql_translation_strict_mode()

    def record(status: str, error: Exception | None = None) -> None:
        _record_rewrite_outcome(dialect, resolved, strict_mode, status, error)

    try:
        originals = [statement for statement in sqlglot.parse(sql, read=resolved) if statement is not None]
        if not originals:
            raise ValueError("No SQL statement to rewrite")
        rewritten_statements = []
        for original in originals:
            rewritten = original.copy() if keep_unchanged and rewrites else original
            for name, args in rewrites:
                rewritten = _rewrite_tree(name, rewritten, resolved, **{"copy": False, **args})
            rewritten_statements.append(rewritten)
        if keep_unchanged and rewritten_statements == originals:
            result = sql
        else:
            result = STATEMENT_SEPARATOR.join(
                _generate_sql(statement, resolved, identify=False) for statement in rewritten_statements
            )
    except Exception as error:
        record("failed" if strict_mode else "fallback", error)
        raise
    record("success")
    return result


def apply_rewrites_or_original(
    sql: str,
    dialect: str,
    rewrites: Sequence[tuple[str, dict]],
    on_unparseable: Callable[[Exception], None],
) -> str:
    from benchbox._vendor.sqlglot.errors import SqlglotError

    try:
        return apply_rewrites(sql, dialect, rewrites)
    except SqlglotError as error:
        if current_sql_translation_strict_mode():
            raise
        on_unparseable(error)
        return sql


def fold_identifier(name: str, quoted: bool, dialect: str) -> str:
    from benchbox._vendor.sqlglot import Dialect, exp

    identifier = exp.to_identifier(name, quoted=quoted)
    return Dialect.get_or_raise(resolve_sql_dialect(dialect)).normalize_identifier(identifier).this


def same_query_structure(original: str, submitted: str, dialect: str) -> bool:
    from benchbox._vendor.sqlglot import exp, parse_one
    from benchbox._vendor.sqlglot.errors import SqlglotError

    resolved = resolve_sql_dialect(dialect)
    try:
        tree = parse_one(submitted, read=resolved)
        expected = parse_one(original, read=resolved)
    except SqlglotError:
        return False
    tree.set("settings", None)
    for identifier in tree.find_all(exp.Identifier):
        identifier.set("quoted", False)
    return bool(tree == expected)


def predicate_conjuncts(predicate: str, dialect: str) -> list[str] | None:
    from benchbox._vendor.sqlglot import exp, parse_one
    from benchbox._vendor.sqlglot.errors import SqlglotError

    resolved = resolve_sql_dialect(dialect)
    try:
        pending = [parse_one(predicate, read=resolved)]
        result = []
        while pending:
            expression = pending.pop()
            inner = expression.unnest()
            if isinstance(inner, exp.And):
                pending.extend((inner.right, inner.left))
            else:
                result.append(expression.sql(dialect=resolved))
        return result
    except SqlglotError:
        return None


def sql_expressions():
    from benchbox._vendor.sqlglot import exp

    return exp


def sql_query_scopes(expression: Any) -> list[Any]:
    from benchbox._vendor.sqlglot.optimizer.scope import traverse_scope

    return traverse_scope(expression)


def parse_sql_statements(sql: str, dialect: str) -> list[Any]:
    from benchbox._vendor import sqlglot

    return [statement for statement in sqlglot.parse(sql, read=resolve_sql_dialect(dialect)) if statement is not None]


def parse_single_statement(sql: str, dialect: str) -> Any:
    from benchbox._vendor.sqlglot.errors import SqlglotError

    try:
        (statement,) = parse_sql_statements(sql, dialect)
    except (SqlglotError, ValueError) as exc:
        raise ValueError(f"Expected one valid {dialect} statement") from exc
    return statement


def rewrite_sql_tree(
    sql: str,
    dialect: str,
    transform: Callable[[Any], Any],
    finalize: Callable[[Any], Any] | None = None,
) -> str:
    from benchbox._vendor import sqlglot

    resolved = resolve_sql_dialect(dialect)
    strict_mode = current_sql_translation_strict_mode()
    try:
        statements = [statement for statement in sqlglot.parse(sql, read=resolved) if statement is not None]
        if len(statements) != 1:
            _record_rewrite_outcome(dialect, resolved, strict_mode, "success")
            return sql
        original = statements[0]
        rewritten = transform(original.copy())
        if rewritten == original:
            result = sql
        else:
            if finalize is not None:
                rewritten = finalize(rewritten)
            result = _generate_sql(rewritten, resolved, identify=False)
    except Exception as error:
        _record_rewrite_outcome(dialect, resolved, strict_mode, "failed" if strict_mode else "fallback", error)
        if strict_mode or isinstance(error, SqliteUnsafeTranslationError):
            raise
        return sql
    _record_rewrite_outcome(dialect, resolved, strict_mode, "success")
    return result


def date_range_frames_to_day_numbers(sql: str) -> str:
    def transform(query):
        from benchbox._vendor.sqlglot import exp

        for window in query.find_all(exp.Window):
            frame = window.args.get("spec")
            if frame is None or frame.args.get("kind") != "RANGE":
                continue
            day_bounds = {
                side: bound
                for side in ("start", "end")
                if isinstance(bound := frame.args.get(side), exp.Interval) and bound.text("unit").upper() == "DAY"
            }
            if not day_bounds:
                continue
            for side, bound in day_bounds.items():
                frame.set(side, exp.Literal.number(bound.this.name))
            for key in window.args["order"].expressions:
                key.set("this", exp.Anonymous(this="UNIX_DATE", expressions=[key.this]))
        return query

    return rewrite_sql_tree(sql, "spark", transform)


def _duckdb_lambda_uses_parameters(lambda_node: Any) -> bool:
    from benchbox._vendor.sqlglot import exp

    names = {parameter.name.lower() for parameter in lambda_node.expressions}
    return any(column.name.lower() in names for column in lambda_node.this.find_all(exp.Column, exp.Identifier))


def duckdb_arrow_lambda_replacements(sql: str) -> list[tuple[int, int, str]]:
    from benchbox._vendor.sqlglot import exp, parse
    from benchbox._vendor.sqlglot.dialects.duckdb import DuckDB
    from benchbox._vendor.sqlglot.errors import SqlglotError
    from benchbox._vendor.sqlglot.tokens import TokenType

    try:
        tokens = DuckDB().tokenize(sql)
        statements = parse(sql, read="duckdb")
    except SqlglotError:
        return []

    first_parameter_offsets = {
        lambda_node.expressions[0].meta["start"]
        for statement in statements
        if statement is not None
        for lambda_node in statement.find_all(exp.Lambda)
        if lambda_node.expressions
        and "start" in lambda_node.expressions[0].meta
        and _duckdb_lambda_uses_parameters(lambda_node)
    }
    if not first_parameter_offsets:
        return []

    replacements: list[tuple[int, int, str]] = []
    for index, token in enumerate(tokens):
        if token.token_type != TokenType.ARROW or index == 0:
            continue
        previous = tokens[index - 1]
        if previous.token_type == TokenType.R_PAREN:
            opener = index - 2
            depth = 1
            while opener >= 0:
                kind = tokens[opener].token_type
                depth += (kind == TokenType.R_PAREN) - (kind == TokenType.L_PAREN)
                if depth == 0:
                    break
                opener -= 1
            if opener < 0 or opener + 1 >= index - 1:
                continue
            start = tokens[opener].start
            first = tokens[opener + 1].start
            parameters = sql[tokens[opener].end + 1 : previous.start].strip()
        else:
            start = first = previous.start
            parameters = sql[previous.start : previous.end + 1]
        if first not in first_parameter_offsets:
            continue
        replacements.append((start, token.end + 1, f"lambda {parameters}:"))
    return replacements


def bind_tables_to_schema(sql: str, dialect: str, schema: str) -> str:
    import importlib

    from benchbox._vendor import sqlglot

    exp = sqlglot.exp
    resolved = resolve_sql_dialect(dialect)
    statements = sqlglot.parse(sql, read=resolved)
    statement = statements[0] if len(statements) == 1 else None
    if not isinstance(statement, exp.Query) or statement.find(exp.DML, exp.DDL, exp.Into):
        raise ValueError("External tables accept only a single read-only query")
    rewrites = importlib.import_module("benchbox._vendor.sqlglot.benchbox.rewrites")
    for table in rewrites.unqualified_tables(statement):
        table.set("db", exp.to_identifier(schema, quoted=True))
    for table in statement.find_all(exp.Table):
        if table.catalog or (table.db and table.db.lower() != schema):
            raise ValueError(f"Query reads {table.sql()}, which is outside the external schema {schema}")
    return _generate_sql(statement, resolved, identify=False)


def unqualified_table_names(sql: str, dialect: str) -> list[str] | None:
    import importlib

    from benchbox._vendor import sqlglot

    resolved = resolve_sql_dialect(dialect)
    try:
        statements = sqlglot.parse(sql, read=resolved)
    except Exception:
        return None
    if not statements or any(statement is None for statement in statements):
        return None
    unqualified_tables = importlib.import_module("benchbox._vendor.sqlglot.benchbox.rewrites").unqualified_tables
    names: list[str] = []
    for statement in statements:
        for table in unqualified_tables(statement):
            name = table.name.upper()
            if name not in names:
                names.append(name)
    return names


def placeholder_names(sql: str, dialect: str) -> list[str]:
    from benchbox._vendor import sqlglot

    resolved = resolve_sql_dialect(dialect)
    exp = sqlglot.exp
    if resolved in {"duckdb", "clickhouse", "postgres", "starrocks", "doris", "trino", "spark", "snowflake"}:
        bind_type = exp.Placeholder
    elif resolved in {"bigquery", "datafusion"}:
        bind_type = exp.Parameter
    else:
        raise ValueError(f"Named SQL parameter discovery is not supported for {resolved}")
    return sorted(
        {
            bind.name
            for statement in sqlglot.parse(sql, read=resolved)
            if statement is not None
            for bind in statement.find_all(bind_type)
            if isinstance(bind.this, (str, exp.Identifier, exp.Var))
            and not (isinstance(bind.this, str) and bind.this.isdecimal())
            and not isinstance(bind.parent, exp.Parameter)
        }
    )


_TSQL_SIZED_TEXT = {
    "VARCHAR": ("VARCHAR", 8000),
    "CHAR": ("VARCHAR", 8000),
    "NVARCHAR": ("NVARCHAR", 4000),
    "NCHAR": ("NVARCHAR", 4000),
}


@cache
def _text_sizing_parser(parser_class: type) -> type:
    from benchbox._vendor.sqlglot import exp

    class TextSizingParser(parser_class):
        def parse(self, raw_tokens, sql=None):
            statements = super().parse(raw_tokens, sql)
            for statement in statements:
                for column in statement.find_all(exp.ColumnDef) if statement is not None else ():
                    kind = column.args.get("kind")
                    if isinstance(kind, exp.DataType) and kind.this.name in _TSQL_SIZED_TEXT and not kind.expressions:
                        name, length = _TSQL_SIZED_TEXT[kind.this.name]
                        kind.replace(exp.DataType.build(f"{name}({length})", dialect="tsql"))
            return statements

    return TextSizingParser


def _tsql_source_dialect(read: str):
    from benchbox._vendor.sqlglot.dialects.dialect import Dialect

    dialect = Dialect.get_or_raise(read)
    dialect.parser_class = _text_sizing_parser(dialect.parser_class)
    return dialect


def translate_ddl(
    ddl: str,
    target_dialect: str,
    source_dialect: str = "standard",
    identify: bool = True,
    **options,
) -> list[str]:
    import importlib
    from dataclasses import fields

    ddl_module = importlib.import_module("benchbox._vendor.sqlglot.benchbox.ddl")
    layout_class = importlib.import_module("benchbox._vendor.sqlglot.benchbox.layout").TableLayout

    def layout(value):
        return layout_class(**value) if isinstance(value, dict) else value

    unknown = set(options) - {field.name for field in fields(ddl_module.DdlOptions)}
    if unknown:
        raise ValueError(f"Unknown DDL options: {sorted(unknown)}")
    if options.get("default_layout") is not None:
        options["default_layout"] = layout(options["default_layout"])
    if options.get("layouts"):
        options["layouts"] = {name: layout(value) for name, value in options["layouts"].items()}
    if isinstance(options.get("singlestore"), dict):
        options["singlestore"] = ddl_module.SingleStoreKeys(**options["singlestore"])
    if isinstance(options.get("type_map"), str):
        engines = importlib.import_module("benchbox._vendor.sqlglot.benchbox.ddl_engines")
        name = f"{options['type_map'].upper()}_TYPE_MAP"
        if not hasattr(engines, name):
            raise ValueError(f"Unknown DDL type map: {options['type_map']!r}")
        options["type_map"] = getattr(engines, name)

    read = resolve_sql_dialect(source_dialect)
    write = resolve_sql_dialect(target_dialect)
    strict_mode = current_sql_translation_strict_mode()
    fingerprint = _fingerprint_sql(ddl) if translation_collection_active() else None
    sqlite_version = sqlite_engine_version() if write == "sqlite" else None
    target, generators = _recording_sqlite_dialect(sqlite_version) if sqlite_version else (write, [])

    def record(status: str, error: Exception | None = None) -> None:
        record_sql_translation_outcome(
            SqlTranslationOutcome(
                source_dialect=source_dialect,
                target_dialect=target_dialect,
                normalized_source_dialect=read,
                normalized_target_dialect=write,
                translator="sqlglot",
                status=status,
                strict_mode=strict_mode,
                error_category=None
                if error is None
                else error.category
                if isinstance(error, SqliteUnsafeTranslationError)
                else "translation_failed",
                message=None if error is None else str(error),
                scope=SCHEMA_DDL_SCOPE,
                query_fingerprint=fingerprint,
                sqlite_version=sqlite_version,
            )
        )

    try:
        statements = ddl_module.transpile_ddl(
            ddl,
            read=_tsql_source_dialect(read) if write == "tsql" else read,
            write=target,
            options=ddl_module.DdlOptions(**options),
            identify=identify and write not in NO_IDENTIFY_DIALECTS,
        )
        if sqlite_version:
            _raise_on_unsafe_sqlite_messages(
                (message for built in generators for message in built.unsupported_messages), sqlite_version
            )
    except Exception as error:
        record("failed", error)
        raise
    record("success")
    return statements


def mooncake_mirror_statements(table: str, staging_table: str, schema: str | None = None) -> list[str]:
    import importlib

    engines = importlib.import_module("benchbox._vendor.sqlglot.benchbox.ddl_engines")
    return engines.mooncake_mirror_statements(table, staging_table, schema)


def schema_ddl_read_dialect(ddl: str, target_dialect: str) -> str:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    trees = sqlglot.parse(ddl, read=resolve_sql_dialect("standard"))
    if any(isinstance(tree, exp.Command) for tree in trees):
        return target_dialect
    return "standard"


def lift_ddl_table_layouts(schema_sql: str, read: str, table_format: str) -> tuple[str, dict[str, dict[str, Any]]]:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    dialect = resolve_sql_dialect(read)
    trees = [tree for tree in sqlglot.parse(schema_sql, read=dialect) if tree is not None]
    layouts: dict[str, dict[str, Any]] = {}
    lifted = False
    for tree in trees:
        properties = tree.args.get("properties") if isinstance(tree, exp.Create) else None
        if not properties or not isinstance(tree.this, exp.Schema) or not isinstance(tree.this.this, exp.Table):
            continue
        partition = next((p for p in properties.expressions if isinstance(p, exp.PartitionedByProperty)), None)
        cluster = next((p for p in properties.expressions if isinstance(p, exp.ClusterProperty)), None)
        if partition is None and cluster is None:
            continue
        partition_nodes = partition.this.expressions if partition is not None else []
        cluster_nodes = cluster.expressions if cluster is not None else []
        simple = (exp.Identifier, exp.Column, exp.ColumnDef)
        if not all(isinstance(node, simple) for node in (*partition_nodes, *cluster_nodes)):
            continue
        layout: dict[str, Any] = {"format": table_format}
        if partition_nodes:
            layout["partition_by"] = [node.name for node in partition_nodes]
        if cluster_nodes:
            layout["cluster_by"] = [node.name for node in cluster_nodes]
        layouts[tree.this.this.name.lower()] = layout
        remaining = [p for p in properties.expressions if p is not partition and p is not cluster]
        if remaining:
            properties.set("expressions", remaining)
        else:
            tree.set("properties", None)
        lifted = True
    if not lifted:
        return schema_sql, {}
    return ";\n".join(_generate_sql(tree, dialect) for tree in trees), layouts


def ddl_column_names(ddl: str, source_dialect: str = "standard") -> dict[str, list[str]]:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    columns: dict[str, list[str]] = {}
    for tree in sqlglot.parse(ddl, read=resolve_sql_dialect(source_dialect)):
        if not isinstance(tree, exp.Create) or not isinstance(tree.this, exp.Schema):
            continue
        table = tree.this.this
        if isinstance(table, exp.Table):
            columns[table.name.lower()] = [column.name for column in tree.this.find_all(exp.ColumnDef)]
    return columns


def contains_division(sql: str, dialect: str) -> bool:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    resolved = resolve_sql_dialect(dialect)
    return sqlglot.parse_one(sql, read=resolved).find(exp.Div) is not None


def _aggregates_outer_select(projection: Any, outer: Any) -> bool:
    from benchbox._vendor.sqlglot import exp

    if projection.find(exp.Window) is not None:
        return False
    return any(node.find_ancestor(exp.Select) is outer for node in projection.find_all(exp.AggFunc))


def outer_select_output_bound(sql: str, dialect: str) -> tuple[int | None, bool]:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    statements = [statement for statement in sqlglot.parse(sql, read=resolve_sql_dialect(dialect)) if statement]
    outer = statements[-1] if statements else None
    while isinstance(outer, exp.Subquery):
        outer = outer.this
    if outer is None:
        return None, False
    limit_node = outer.args.get("limit")
    limit = None
    if isinstance(limit_node, exp.Limit) and isinstance(limit_node.expression, exp.Literal):
        limit = int(limit_node.expression.this)
    one_row = (
        isinstance(outer, exp.Select)
        and not outer.args.get("group")
        and not outer.args.get("having")
        and not outer.args.get("offset")
        and all(_aggregates_outer_select(projection, outer) for projection in outer.expressions)
    )
    return limit, one_row


def is_create_table(ddl: str) -> bool:
    body = "\n".join(line for line in ddl.splitlines() if not line.lstrip().startswith("--"))
    return body.lstrip().upper().startswith("CREATE TABLE")


def _clickhouse_null_join_enabled(value: Any) -> bool:
    from benchbox._vendor.sqlglot import exp

    while isinstance(value, exp.Pos):
        value = value.this
    if isinstance(value, exp.Boolean):
        return value.this is True
    if not isinstance(value, exp.Literal):
        return False
    return value.to_py() == 1 if value.is_number else value.name.lower() in {"1", "true"}


def clickhouse_attached_settings(statement: str) -> dict[str, str | int | float] | None:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    node = sqlglot.parse_one(statement, read="clickhouse")
    for part in node.walk():
        assignments = (part.this,) if isinstance(part, exp.SetItem) else part.args.get("settings") or ()
        for item in assignments:
            if not isinstance(item, exp.EQ):
                continue
            name = item.this.name
            if "\\" in name:
                raise ValueError("Escaped ClickHouse setting names cannot be checked for join_use_nulls")
            if name.lower() == "profile":
                raise ValueError("ClickHouse settings profiles cannot guarantee join_use_nulls = 1")
            if name.lower() == "join_default_strictness":
                if not isinstance(item.expression, exp.Literal) or item.expression.name.upper() != "ALL":
                    raise ValueError("ClickHouse workload SQL must preserve join_default_strictness = 'ALL'")
            if name.lower() == "join_use_nulls" and not _clickhouse_null_join_enabled(item.expression):
                raise ValueError("ClickHouse workload SQL must preserve join_use_nulls = 1")
    if not isinstance(node, exp.Query):
        return None
    while isinstance(node, exp.SetOperation) and not node.args.get("settings"):
        node = node.expression
    attached: dict[str, str | int | float] = {}
    for item in node.args.get("settings") or ():
        if not isinstance(item, exp.EQ):
            continue
        negative = isinstance(item.expression, exp.Neg)
        value = item.expression.this if negative else item.expression
        if not isinstance(value, exp.Literal):
            continue
        if value.is_number:
            number = int(value.name) if value.is_int else float(value.name)
            attached[item.this.name] = -number if negative else number
        elif not negative:
            attached[item.this.name] = value.name
    return attached


def is_unfiltered_update_or_delete(sql: str, dialect: str) -> bool:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql, read=resolve_sql_dialect(dialect))
    except Exception:
        return False
    return isinstance(tree, (exp.Update, exp.Delete)) and not tree.args.get("where")


def create_table_shape(ddl: str, source_dialect: str = "standard") -> tuple[str, list[str], list[str]]:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    tree = sqlglot.parse_one(ddl, read=resolve_sql_dialect(source_dialect))
    if not isinstance(tree, exp.Create) or not isinstance(tree.this, exp.Schema):
        return "", [], []
    columns = [column.name.lower() for column in tree.find_all(exp.ColumnDef)]
    key = [
        identifier.name.lower()
        for primary in tree.find_all(exp.PrimaryKey)
        for identifier in primary.find_all(exp.Identifier)
    ]
    key += [
        column.name.lower()
        for column in tree.find_all(exp.ColumnDef)
        if any(
            isinstance(c.args.get("kind"), exp.PrimaryKeyColumnConstraint) for c in column.args.get("constraints") or []
        )
    ]
    return tree.this.this.name.lower(), columns, key


def split_ranking_clauses(sql: str, column_names: list[str]) -> tuple[int | None, list[str]]:
    from benchbox._vendor import sqlglot
    from benchbox._vendor.sqlglot import exp

    tree = sqlglot.parse_one(sql, read="duckdb")
    limit = tree.args.get("limit")
    if isinstance(tree, exp.Subquery) or any(inner is not limit for inner in tree.find_all(exp.Limit)):
        raise ValueError("Unsupported pinned statement shape")
    order = tree.args.get("order")
    terms: list[str] = []
    for ordered in order.expressions if order is not None else ():
        term = ordered.copy()
        term.set("this", _output_column_term(ordered.this.copy(), column_names, tree.selects))
        terms.append(term.sql("duckdb"))
    return None if limit is None else int(limit.expression.name), terms


def _output_column_term(node: Any, names: list[str], projections: list[Any]) -> Any:
    from benchbox._vendor.sqlglot import exp

    if isinstance(node, exp.Literal) and node.is_int:
        return exp.column(f"c{int(node.name) - 1}")
    if isinstance(node, exp.Column) and not node.table and names.count(node.name.lower()) == 1:
        return exp.column(f"c{names.index(node.name.lower())}")
    if not any(projection.is_star for projection in projections):
        for index, projection in enumerate(projections):
            if node == projection.unalias():
                return exp.column(f"c{index}")
    return node.transform(
        lambda part: exp.column(f"c{names.index(part.name.lower())}") if isinstance(part, exp.Column) else part
    )
