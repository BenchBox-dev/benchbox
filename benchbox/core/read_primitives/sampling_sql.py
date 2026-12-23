from __future__ import annotations

from functools import lru_cache
from typing import Any

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.utils.dialect_utils import parse_single_statement, sql_expressions

SUMMARY_COLUMNS = ("sampled_rows", "avg_price", "flag_a", "flag_n", "flag_r")

SYSTEM_PERCENT = 10
BERNOULLI_PERCENT = 1
RANDOM_FILTER_PERCENT_OF_SYSTEM = 0.1
RANDOM_FILTER_PERCENT = 0.01
LIMIT_ROWS = 100
KEY_DENOMINATOR = 10
TOPN_KEYS = ("l_orderkey", "l_linenumber")
FIXED_SIZE_IDS = frozenset({"sampling_limit", "sampling_random_topn", "sampling_topn"})
CAPPED_IDS = FIXED_SIZE_IDS | {"sampling_system_random_topn"}
NOMINAL_FRACTIONS = {
    "sampling_random_filter": RANDOM_FILTER_PERCENT,
    "sampling_system": SYSTEM_PERCENT / 100,
    "sampling_bernoulli": BERNOULLI_PERCENT / 100,
    "sampling_system_random": SYSTEM_PERCENT * RANDOM_FILTER_PERCENT_OF_SYSTEM / 100,
    "sampling_key": 1 / KEY_DENOMINATOR,
}

_ROW_PERCENT_DIALECTS = {"spark", "databricks"}
_NO_TABLESAMPLE_DIALECTS = {"sqlite", "clickhouse", "redshift"}
_SUPPORTED = {
    "duckdb",
    "postgres",
    "bigquery",
    "snowflake",
    *_NO_TABLESAMPLE_DIALECTS,
    *_ROW_PERCENT_DIALECTS,
}


def _summary(clauses: str) -> str:
    inner = f"SELECT l_extendedprice, l_returnflag FROM lineitem{clauses}"
    flags = ", ".join(
        f"COUNT(CASE WHEN l_returnflag = '{flag.upper()}' THEN 1 END) AS flag_{flag}" for flag in ("a", "n", "r")
    )
    return f"SELECT COUNT(*) AS sampled_rows, AVG(l_extendedprice) AS avg_price, {flags} FROM ({inner}) AS sampled"


_SYSTEM = f" TABLESAMPLE SYSTEM ({SYSTEM_PERCENT})"
_RANDOM_AFTER_SYSTEM = f" WHERE RANDOM() < {RANDOM_FILTER_PERCENT_OF_SYSTEM}"
_LIMIT = f" LIMIT {LIMIT_ROWS}"
_TOP = f" ORDER BY RANDOM(){_LIMIT}"

SAMPLING_QUERIES = {
    "sampling_full_scan": _summary(""),
    "sampling_limit": _summary(_LIMIT),
    "sampling_random_filter": _summary(f" WHERE RANDOM() < {RANDOM_FILTER_PERCENT}"),
    "sampling_system": _summary(_SYSTEM),
    "sampling_bernoulli": _summary(f" TABLESAMPLE BERNOULLI ({BERNOULLI_PERCENT})"),
    "sampling_system_random": _summary(_SYSTEM + _RANDOM_AFTER_SYSTEM),
    "sampling_random_topn": _summary(_TOP),
    "sampling_system_random_topn": _summary(_SYSTEM + _RANDOM_AFTER_SYSTEM + _TOP),
    "sampling_topn": _summary(f" ORDER BY {', '.join(TOPN_KEYS)}{_LIMIT}"),
    "sampling_key": _summary(f" SAMPLE 1/{KEY_DENOMINATOR}"),
}


def _number(node: Any) -> float | None:
    exp = sql_expressions()

    if node is None:
        return None
    if isinstance(node, exp.Div):
        return float(node.this.name) / float(node.expression.name)
    return float(node.name)


def _sort_key(ordered: Any) -> tuple[str, bool]:
    exp = sql_expressions()

    key = ordered.this
    if key.find(exp.Rand) is not None:
        return "random", False
    return key.name if isinstance(key, exp.Column) else "expression", bool(ordered.args.get("desc"))


def _signature(tree: Any, *, percent_method: str | None = None) -> tuple:
    exp = sql_expressions()

    table = tree.find(exp.Table)
    inner = None if table is None else table.find_ancestor(exp.Select)
    if inner is None:
        return ("no-source-select",)
    samples = tuple(
        (
            percent_method if sample.args.get("method") is None else sample.args["method"].name.upper(),
            _number(sample.args.get("percent")),
            _number(sample.args.get("size")),
        )
        for sample in tree.find_all(exp.TableSample)
    )
    where = inner.args.get("where")
    threshold = None
    if where is not None:
        comparison = where.find(exp.LT)
        if comparison is None or comparison.this.find(exp.Rand) is None:
            threshold = "non-random-filter"
        else:
            threshold = _number(comparison.expression)
    order = inner.args.get("order")
    limit = inner.args.get("limit")
    return (
        tuple(tree.named_selects),
        samples,
        threshold,
        () if order is None else tuple(_sort_key(ordered) for ordered in order.expressions),
        None if limit is None else _number(limit.expression),
    )


@lru_cache(maxsize=16)
def _expected(sql: str, source: str) -> tuple:
    return _signature(parse_single_statement(sql, source))


def translate_sampling_query(query_id: str, dialect: str) -> str:
    from benchbox.utils.dialect_utils import (
        SQLTranslationError,
        UnknownSqlDialectError,
        resolve_sql_dialect,
        translate_sql_query,
    )

    sql = SAMPLING_QUERIES[query_id]
    try:
        target = resolve_sql_dialect(dialect)
    except UnknownSqlDialectError as exc:
        raise QuerySkippedError(str(exc)) from exc

    keyed = query_id == "sampling_key"
    if (
        target not in _SUPPORTED
        or (keyed and target != "clickhouse")
        or (query_id == "sampling_bernoulli" and target == "bigquery")
        or (not keyed and target in _NO_TABLESAMPLE_DIALECTS and "TABLESAMPLE" in sql)
        or (target == "snowflake" and " WHERE " in sql)
    ):
        raise QuerySkippedError(f"{query_id} is not supported on {dialect}")

    source = resolve_sql_dialect("clickhouse" if keyed else "netezza")
    try:
        translated = translate_sql_query(
            sql, target, source_dialect=source, strict="raise_unsupported", scope="workload_query"
        )
        actual = _signature(
            parse_single_statement(translated, target),
            percent_method="BERNOULLI" if target in _ROW_PERCENT_DIALECTS else None,
        )
    except (SQLTranslationError, ValueError, ZeroDivisionError) as exc:
        raise QuerySkippedError(f"{query_id} was not preserved on {dialect}: {exc}") from exc
    if actual != _expected(sql, source):
        raise QuerySkippedError(f"{query_id} translation changed sampling semantics on {dialect}")
    return translated
