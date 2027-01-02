# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from typing import Any

from benchbox.core.ssb.schema import TABLES
from benchbox.core.tpchavoc.validation import ResultValidator, ValidationError
from benchbox.platforms.base.result_capture import materialized_result_validation

MATRIX_MODULE = "tests/integration/test_local_platform_benchmark_matrix.py"

ADAPTER_PARITY_MODULE = "tests/integration/test_local_adapter_value_parity.py"

SQLITE_VALUE_PARITY_NODE = f"{MATRIX_MODULE}::test_sqlite_ssb_fixed_seed_value_parity"

ADAPTER_PARITY_PLATFORMS: tuple[str, ...] = ("duckdb", "datafusion", "clickhouse-local")

REQUIRED_LOCAL_CASES: tuple[str, ...] = (
    f"{MATRIX_MODULE}::test_local_platform_benchmark_matrix[tpch-duckdb]",
    f"{MATRIX_MODULE}::test_local_platform_benchmark_matrix[tpcds-duckdb]",
    f"{MATRIX_MODULE}::test_local_platform_benchmark_matrix[tpch-datafusion]",
    f"{MATRIX_MODULE}::test_local_dataframe_platform_benchmark_matrix[tpch-polars-df]",
    SQLITE_VALUE_PARITY_NODE,
    *(f"{ADAPTER_PARITY_MODULE}::test_adapter_value_parity[{platform}]" for platform in ADAPTER_PARITY_PLATFORMS),
)

SQLITE_CASE_SCALE_FACTOR = 0.01
SQLITE_CASE_SEED = 42
SQLITE_CASE_QUERY_IDS: tuple[str, ...] = ("1.1", "1.2", "2.1")
SQLITE_CASE_ITERATIONS = 3
VALUE_TOLERANCE = 1e-10
QUOTIENT_RELATIVE_TOLERANCE = 1e-12
QUOTIENT_MIN_DECIMAL_SCALE = 6

SSB_TABLE_NAMES: tuple[str, ...] = tuple(TABLES)


class RequiredCaseError(AssertionError):
    pass


def check_inventory(node_ids: Iterable[str]) -> None:
    observed = Counter(node_ids)
    expected = Counter(REQUIRED_LOCAL_CASES)
    duplicates = sorted(node for node, count in observed.items() if count > 1)
    missing = sorted(set(expected) - set(observed))
    extra = sorted(set(observed) - set(expected))
    if duplicates or missing or extra:
        raise RequiredCaseError(
            f"required local-case inventory mismatch: missing={missing}, extra={extra}, duplicates={duplicates}"
        )


def check_collected(collected: Iterable[str]) -> None:
    present = set(collected)
    missing = sorted(node for node in REQUIRED_LOCAL_CASES if node not in present)
    if missing:
        raise RequiredCaseError(f"required local cases are not collected by pytest: {missing}")


def expected_measurement_multiset(
    query_ids: Sequence[str] = SQLITE_CASE_QUERY_IDS,
    iterations: int = SQLITE_CASE_ITERATIONS,
) -> Counter[str]:
    return Counter({str(query_id): iterations for query_id in query_ids})


def check_measurement_multiset(queries: Iterable[Mapping[str, Any]], expected: Counter[str]) -> None:
    measured = [q for q in queries if q.get("run_type") == "measurement"]
    failed = [str(q.get("id")) for q in measured if q.get("status") != "SUCCESS"]
    if failed:
        raise RequiredCaseError(f"non-successful measurement rows: {sorted(failed)}")
    observed = Counter(str(q.get("id")).removeprefix("Q") for q in measured)
    if observed != expected:
        raise RequiredCaseError(
            f"measurement-ID multiset mismatch: expected={dict(sorted(expected.items()))}, "
            f"observed={dict(sorted(observed.items()))}"
        )


def check_tables_populated(row_counts: Mapping[str, int], tables: Sequence[str] = SSB_TABLE_NAMES) -> None:
    missing = sorted(set(tables) - set(row_counts))
    empty = sorted(name for name in tables if name in row_counts and int(row_counts[name]) <= 0)
    if missing or empty:
        raise RequiredCaseError(f"table population failed: missing={missing}, empty={empty}")


def check_rows_match(
    reference_rows: Sequence[tuple[Any, ...]],
    actual_rows: Sequence[tuple[Any, ...]],
    query_id: str,
    tolerance: float = VALUE_TOLERANCE,
) -> None:
    if not reference_rows:
        raise RequiredCaseError(f"Q{query_id}: reference result is empty; value proof is vacuous")
    validator = ResultValidator(tolerance=tolerance)
    try:
        validator.validate_results_exact(
            [tuple(row) for row in reference_rows],
            [tuple(row) for row in actual_rows],
            query_id=int(query_id.replace(".", "")),
            variant_id=0,
        )
    except ValidationError as exc:
        raise RequiredCaseError(f"Q{query_id}: SQLite rows differ from reference: {exc}") from exc


def execute_materialized(
    adapter: Any, connection: Any, sql: str, query_id: str, benchmark_type: str
) -> list[tuple[Any, ...]]:
    delivered: list[tuple[str, list[tuple[Any, ...]]]] = []
    with materialized_result_validation(
        lambda seen_id, rows: delivered.append((seen_id, [tuple(row) for row in rows]))
    ):
        result = adapter.execute_query(
            connection, sql, query_id, benchmark_type=benchmark_type, validate_row_count=False
        )
    if result["status"] != "SUCCESS":
        raise RequiredCaseError(f"Q{query_id}: adapter execution failed: {result.get('error')}")
    if [seen_id for seen_id, _ in delivered] != [query_id]:
        raise RequiredCaseError(
            f"Q{query_id}: materialized-result callback did not run exactly once: {[seen for seen, _ in delivered]}"
        )
    rows = delivered[0][1]
    if len(rows) != result["rows_returned"]:
        raise RequiredCaseError(
            f"Q{query_id}: callback received {len(rows)} rows, adapter reported {result['rows_returned']}"
        )
    return rows


def _is_quotient(actual: Any, exact: Fraction) -> bool:
    if isinstance(actual, Decimal):
        exponent = actual.as_tuple().exponent
        if not isinstance(exponent, int) or -exponent < QUOTIENT_MIN_DECIMAL_SCALE:
            return False
        return abs(Fraction(actual) - exact) < Fraction(1, 10**-exponent)
    return (
        isinstance(actual, float)
        and math.isfinite(actual)
        and abs(Fraction(actual) - exact) <= abs(exact) * Fraction(QUOTIENT_RELATIVE_TOLERANCE)
    )


def _is_typed_cell(actual: Any, expected: Any) -> bool:
    if isinstance(expected, Fraction):
        return _is_quotient(actual, expected)
    return type(actual) is type(expected) and actual == expected


def check_typed_rows(
    expected_rows: Sequence[tuple[Any, ...]], actual_rows: Sequence[tuple[Any, ...]], query_id: str
) -> None:
    if not expected_rows:
        raise RequiredCaseError(f"Q{query_id}: expected result is empty; value proof is vacuous")
    if len(expected_rows) != len(actual_rows):
        raise RequiredCaseError(f"Q{query_id}: row count {len(actual_rows)} != {len(expected_rows)}")
    for index, (expected, actual) in enumerate(zip(expected_rows, actual_rows, strict=True)):
        if len(expected) != len(actual) or not all(map(_is_typed_cell, actual, expected)):
            raise RequiredCaseError(f"Q{query_id}: row {index}: {actual!r} != {expected!r}")


def check_top_n(
    candidates: Sequence[tuple[Any, ...]],
    actual_rows: Sequence[tuple[Any, ...]],
    sort_key: Callable[[tuple[Any, ...]], Any],
    limit: int,
    query_id: str,
) -> None:
    if len(candidates) <= limit:
        raise RequiredCaseError(f"Q{query_id}: LIMIT {limit} does not truncate {len(candidates)} candidates")
    remaining = Counter(tuple((type(cell), cell) for cell in row) for row in candidates)
    for row in actual_rows:
        typed = tuple((type(cell), cell) for cell in row)
        if not remaining[typed]:
            raise RequiredCaseError(f"Q{query_id}: {row!r} is not an unused row of the untruncated result")
        remaining[typed] -= 1
    expected_keys = sorted(map(sort_key, candidates))[:limit]
    actual_keys = [sort_key(row) for row in actual_rows]
    if actual_keys != expected_keys:
        raise RequiredCaseError(f"Q{query_id}: ORDER BY keys {actual_keys} != {expected_keys}")
