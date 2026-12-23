from __future__ import annotations

import contextlib
import io
import json
import tempfile
from pathlib import Path
from typing import Any

from benchbox.core.qualification.execution import cursor_executor
from benchbox.core.tpcds.qualification import library
from benchbox.core.tpcds.qualification.row_evidence import describe_error, evidence_path, read_rows
from benchbox.core.tpcds.qualification.runner import load_inputs
from benchbox.core.tpcds.qualification.verification import Reference, ranking_query, trailing_offset

Failures = dict[str, dict[str, dict[str, Any]]]


def _loaded_table_hashes(events: Path) -> list[Any]:
    if not events.exists():
        return []
    records = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    return [record["table_data_sha256"] for record in records if record.get("event") == "loaded"]


def _statement_failure(
    query: str,
    record: dict[str, Any] | None,
    path: Path,
    columns: list[tuple[str, str]],
    reference: Reference,
) -> dict[str, Any] | None:
    if record is None or "rows_sha256" not in record:
        return {"reason": "row_evidence_missing"}
    try:
        candidate = read_rows(path, record["rows_sha256"])
    except (OSError, ValueError):
        return {"reason": "row_evidence_invalid"}
    try:
        if reference.matches(candidate):
            return None
        return {"reason": "dataframe_to_sql_divergence", **reference.locate(candidate, columns)}
    except Exception as exc:
        return {"reason": "replay_exception", **describe_error(exc)}


def _replay_statements(
    connection: Any,
    prepared: dict[str, Any],
    private_dir: Path,
    results: dict[str, dict[str, dict[str, Any]]],
    incomplete: set[str],
    failures: Failures,
) -> None:
    execute = cursor_executor(connection)
    for query in library.STATEMENTS:
        sql = prepared["sql"][query]
        try:
            columns, rows = execute(sql)
            ranked = execute(ranking_query(sql, columns))[1]
            reference = Reference(rows, ranked, len(columns), offset=trailing_offset(sql))
        except Exception as exc:
            for engine in results:
                failures[engine][query] = {"reason": "reference_exception", **describe_error(exc)}
            continue
        for engine, records in results.items():
            if query not in records and engine in incomplete:
                continue
            failure = _statement_failure(
                query,
                records.get(query),
                evidence_path(private_dir, engine, query),
                columns,
                reference,
            )
            if failure is not None:
                failures[engine][query] = failure


def replay_failures(
    directory: Path,
    private_dir: Path,
    results: dict[str, dict[str, dict[str, Any]]],
    incomplete: set[str],
    answers_dir: Path | None = None,
) -> Failures:
    failures: Failures = {engine: {} for engine in results}
    loaded = {engine: _loaded_table_hashes(directory / f"{engine}.jsonl") for engine in results}
    for engine, hashes in loaded.items():
        if not hashes and engine not in incomplete:
            failures[engine]["engine"] = {"reason": "no_loaded_event"}
    if not any(loaded.values()):
        return failures
    if answers_dir is None:
        from benchbox.core.expected_results.loader import _find_tpcds_answers_dir

        answers_dir = _find_tpcds_answers_dir()
    with tempfile.TemporaryDirectory(prefix="replay-tables-", dir=private_dir) as tables:
        with contextlib.redirect_stdout(io.StringIO()):
            prepared = library.prepare_inputs(answers_dir, "duckdb")
            connection, _, _, table_hashes = load_inputs(
                Path(tables), prepared["generator"], "TPC-DS qualification replay"
            )
        try:
            replayable = {}
            for engine, hashes in loaded.items():
                if not hashes:
                    continue
                if hashes == [table_hashes]:
                    replayable[engine] = results[engine]
                else:
                    failures[engine]["engine"] = {"reason": "input_mismatch"}
            if replayable:
                _replay_statements(connection, prepared, private_dir, replayable, incomplete, failures)
        finally:
            connection.close()
    return failures
