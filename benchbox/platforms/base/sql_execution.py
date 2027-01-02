from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from typing import Any

from benchbox.core.results.fetch_mode import FETCH_MODE_ROWS
from benchbox.core.results.models import QueryExecution
from benchbox.core.results.platform_timing import is_throughput_stream_active
from benchbox.core.results.query_execution import query_execution_to_legacy_dict
from benchbox.core.results.timer_scope import RequestLedger, outside_query_timer
from benchbox.platforms.base.arrow_result import fetch_result
from benchbox.utils.clock import elapsed_seconds, mono_time

logger = logging.getLogger(__name__)


def require_count_result(result: Any, table: str) -> Any:
    if not result:
        raise RuntimeError(f"The row count query for table {table} returned no rows")
    return result


def join_explain_rows(plan_rows: Sequence[Any] | None) -> str | None:
    if not plan_rows:
        return None
    parts: list[str] = []
    for row in plan_rows:
        if row is None:
            continue
        if isinstance(row, dict):
            values = list(row.values())
            cell = values[0] if len(values) == 1 else row
        elif isinstance(row, (str, bytes, bytearray)):
            cell = row
        else:
            try:
                cell = row[0]
            except IndexError:
                cell = None
            except (TypeError, KeyError):
                cell = row
        if cell is None:
            continue
        if isinstance(cell, (dict, list)):
            parts.append(json.dumps(cell))
        elif isinstance(cell, (bytes, bytearray)):
            parts.append(bytes(cell).decode("utf-8", errors="replace"))
        else:
            parts.append(str(cell))
    text = "\n".join(parts)
    return text or None


def get_query_plan_from_cursor(
    connection: Any,
    query: str,
    explain_prefix: str = "EXPLAIN",
    logger: logging.Logger | None = None,
) -> str | None:
    log = logger or logging.getLogger(__name__)
    cursor = connection.cursor()
    try:
        cursor.execute(f"{explain_prefix} {query}")
        plan_rows = cursor.fetchall()
        return join_explain_rows(plan_rows) or ""
    except Exception as e:
        from benchbox.platforms.base.result_capture import note_explain_error

        note_explain_error(e)
        log.warning("Could not get query plan via EXPLAIN: %s", e)
        return None
    finally:
        cursor.close()


def execute_sql_query(
    connection: Any,
    query: str,
    query_id: str,
    *,
    log_verbose: Callable[[str], None],
    build_query_result_with_validation: Callable[..., dict[str, Any]],
    benchmark_type: str | None = None,
    scale_factor: float | None = None,
    validate_row_count: bool = True,
    stream_id: int | None = None,
    fetch_mode: str = FETCH_MODE_ROWS,
    fetch_arrow: Callable[[Any], Any] | None = None,
    timing_fields_for: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ledger = RequestLedger()
    is_throughput = is_throughput_stream_active()
    log_verbose(f"Executing query {query_id}")

    _owns_cursor = callable(getattr(connection, "cursor", None))
    cursor = None
    start_time = mono_time()
    try:
        with outside_query_timer():
            cursor = connection.cursor() if _owns_cursor else connection
        start_time = mono_time()
        ledger.add_request()
        cursor.execute(query)
        fetched = fetch_result(
            fetch_mode,
            fetch_rows=lambda: [] if getattr(cursor, "description", ()) is None else cursor.fetchall(),
            fetch_arrow=None if fetch_arrow is None else lambda: fetch_arrow(cursor),
        )

        execution_time = elapsed_seconds(start_time)
        actual_row_count = fetched.row_count

        validation_result = None
        result_digest = None
        with outside_query_timer():
            if validate_row_count and benchmark_type:
                from benchbox.core.validation.query_validation import QueryValidator

                validator = QueryValidator()
                validation_result = validator.validate_query_result(
                    benchmark_type=benchmark_type,
                    query_id=query_id,
                    actual_row_count=actual_row_count,
                    scale_factor=scale_factor,
                    stream_id=stream_id,
                )

            from benchbox.core.results.result_digest import compute_emitted_result_digest, result_digest_enabled

            if result_digest_enabled() and not is_throughput:
                result_digest = compute_emitted_result_digest(fetched.rows)

        timing_fields = (
            timing_fields_for(
                connection, ledger, rows=fetched.rows, elapsed_seconds=execution_time, is_throughput=is_throughput
            )
            if timing_fields_for is not None
            else None
        )

        return build_query_result_with_validation(
            query_id=query_id,
            execution_time=execution_time,
            actual_row_count=actual_row_count,
            first_row=fetched.first_row,
            validation_result=validation_result,
            result_digest=result_digest,
            materialized_rows=fetched.rows,
            fetch_mode=fetched.fetch_mode,
            **({"timing_fields": timing_fields} if timing_fields else {}),
        )

    except Exception as exc:
        execution_time = elapsed_seconds(start_time)
        try:
            real_conn = connection if _owns_cursor else getattr(cursor, "connection", None)
            if real_conn is not None and hasattr(real_conn, "rollback"):
                real_conn.rollback()
        except Exception:
            pass
        execution = QueryExecution(
            query_id=query_id,
            stream_id=None,
            execution_order=None,
            execution_time_seconds=execution_time,
            status="FAILED",
            rows_returned=0,
            error_message=str(exc),
            error_type=type(exc).__name__,
            iteration=None,
            run_type=None,
        )
        return query_execution_to_legacy_dict(
            execution,
            include_milliseconds=False,
            include_seconds=True,
            error_field="error",
        )
    finally:
        if _owns_cursor and cursor is not None:
            cursor.close()
