from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

DOCUMENTED_PLATFORM_QUERY_EXCLUSIONS: dict[tuple[str, str], dict[str, frozenset[str]]] = {
    ("tpcds_obt", "clickhouse-local"): {
        "driver_versions": frozenset({"4.1.6"}),
        "query_ids": frozenset({"41", "44"}),
    },
}


DATA_REFRESHED_REASON = "data refreshed"
WITHIN_TOLERANCE_REASON = "within tolerance"
WITHIN_RANGE_REASON = "within range"
PARAMETER_SENSITIVE_REASON = "parameter sensitive"
REFERENCE_DATA_DIFFERS_REASON = "reference data differs"
EMPTY_ROLLUP_REASON = "empty rollup"
NOT_APPLICABLE_REASON = "row count not applicable"
NO_REFERENCE_VALIDATION_STATUS = "NO_REFERENCE"
NO_REFERENCE_REASON = "no row-count reference at this scale factor"
NOT_VALIDATED_VALIDATION_STATUS = "NOT_VALIDATED"
PASSED_VALIDATION_STATUS = "PASSED"
FAILED_VALIDATION_STATUS = "FAILED"
PARTIAL_VALIDATION_STATUS = "PARTIAL"
QUALIFICATION_PASSED_STATUS = "passed"
DOCUMENTED_ROW_COUNT_SKIP_REASONS: tuple[str, ...] = (
    DATA_REFRESHED_REASON,
    WITHIN_TOLERANCE_REASON,
    WITHIN_RANGE_REASON,
    PARAMETER_SENSITIVE_REASON,
    REFERENCE_DATA_DIFFERS_REASON,
    EMPTY_ROLLUP_REASON,
)


def within_tolerance_warning(actual: int, expected: int) -> str:
    return f"{WITHIN_TOLERANCE_REASON}: row count {actual} against reference count {expected} is not an exact match"


def within_range_warning(actual: int) -> str:
    return (
        f"{WITHIN_RANGE_REASON}: row count {actual} passed the accepted range check; no single reference count applies"
    )


def maintenance_row_count_validation(rows_affected: Any) -> dict[str, Any]:
    actual = int_or_none(rows_affected)
    return {
        "status": "SKIPPED",
        "expected": None,
        "actual": actual if actual is not None and actual >= 0 else None,
        "warning": f"{NOT_APPLICABLE_REASON}: a data maintenance function changes data and returns no query result",
    }


def passed_stream_check_matches(check: str, bound: Any, actual: int | None) -> bool:
    if actual is None:
        return False
    if check == "never_empty":
        return actual > 0
    if not isinstance(bound, str):
        return False
    match = re.fullmatch(r"([0-9]+) to ([0-9]+)", bound)
    if match is None:
        return False
    low, high = (int(part) for part in match.groups())
    return low <= actual <= high


def row_count_skip_is_documented(evidence: Any, *, maintenance: bool = False) -> bool:
    warning = evidence.get("warning") if isinstance(evidence, dict) else None
    reasons = (
        (*DOCUMENTED_ROW_COUNT_SKIP_REASONS, NOT_APPLICABLE_REASON)
        if maintenance
        else DOCUMENTED_ROW_COUNT_SKIP_REASONS
    )
    return isinstance(warning, str) and warning.startswith(tuple(f"{reason}:" for reason in reasons))


def _driver_versions(data: dict[str, Any]) -> set[str]:
    versions: set[str] = set()
    execution = data.get("execution")
    platform = data.get("platform")
    config = platform.get("config") if isinstance(platform, dict) else None
    for section in (execution, config):
        if isinstance(section, dict) and section.get("driver_version_actual"):
            versions.add(str(section["driver_version_actual"]).strip())
    return versions


def _summary_counts_match(data: dict[str, Any], failed_rows: int) -> bool:
    summary = data.get("summary")
    queries = summary.get("queries") if isinstance(summary, dict) else None
    if not isinstance(queries, dict):
        return False
    failed = int_or_none(queries.get("failed"))
    passed = int_or_none(queries.get("passed"))
    total = int_or_none(queries.get("total"))
    skipped = int_or_none(queries.get("skipped")) or 0
    if failed is None or passed is None or total is None:
        return False
    return failed == failed_rows and total == passed + failed + skipped


def documented_exclusions_cover_failures(data: dict[str, Any]) -> bool:
    benchmark = data.get("benchmark")
    platform = data.get("platform")
    if not isinstance(benchmark, dict) or not isinstance(platform, dict):
        return False
    platform_id = re.sub(r"[\s_]+", "-", str(platform.get("name") or "").strip().lower())
    rule = DOCUMENTED_PLATFORM_QUERY_EXCLUSIONS.get((str(benchmark.get("id") or "").strip().lower(), platform_id))
    queries = data.get("queries")
    if rule is None or not isinstance(queries, list):
        return False
    versions = _driver_versions(data)
    if not versions or not versions <= rule["driver_versions"]:
        return False
    failed_rows = [row for row in queries if _query_row_failed(row)]
    failed_ids = {str(row.get("id")) for row in failed_rows}
    if not failed_ids or not failed_ids <= rule["query_ids"]:
        return False
    return _summary_counts_match(data, len(failed_rows))


def bundle_failed_query_count(data: Mapping[str, Any]) -> int:
    summary = data.get("summary")
    if isinstance(summary, dict):
        queries = summary.get("queries")
        if isinstance(queries, dict):
            failed = int_or_none(queries.get("failed"))
            if failed is not None and failed > 0:
                return failed

            total = int_or_none(queries.get("total"))
            passed = int_or_none(queries.get("passed"))
            skipped = int_or_none(queries.get("skipped")) or 0
            if total is not None and passed is not None and total > passed + skipped:
                return max(total - passed - skipped, 0)

    query_rows = data.get("queries")
    if isinstance(query_rows, list):
        return sum(1 for query in query_rows if _query_row_failed(query))
    return 0


def int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def is_scored_query_phase(test_type: Any) -> bool:
    return str(test_type or "").strip().lower() != "maintenance"


def _row_statuses(query_rows: Any) -> list[tuple[bool, str, Mapping[str, Any], bool]]:
    if not isinstance(query_rows, list):
        return []
    rows: list[tuple[bool, str, Mapping[str, Any], bool]] = []
    for query in query_rows:
        if not isinstance(query, Mapping):
            continue
        run_type = str(query.get("run_type") or "measurement").strip().lower()
        maintenance = not is_scored_query_phase(query.get("test_type"))
        evidence = query.get("row_count_validation")
        if isinstance(evidence, Mapping):
            rows.append(
                (run_type == "measurement", str(evidence.get("status") or "").strip().upper(), evidence, maintenance)
            )
        elif run_type == "measurement" and not maintenance:
            rows.append((True, "UNVALIDATED", {}, maintenance))
    return rows


def row_counts_checked(query_rows: Any) -> bool:
    statuses = [status for measurement, status, _, _ in _row_statuses(query_rows) if measurement]
    return "PASSED" in statuses and "UNVALIDATED" not in statuses


def has_failed_query_validation(query_rows: Any) -> bool:
    return any(status == "FAILED" for _, status, _, _ in _row_statuses(query_rows))


def qualification_status(validation: Any) -> str | None:
    receipt = validation.get("qualification") if isinstance(validation, Mapping) else None
    if not isinstance(receipt, Mapping):
        return None
    return str(receipt.get("status") or "").strip().lower()


def qualification_failed(validation: Any) -> bool:
    status = qualification_status(validation)
    return status is not None and status != QUALIFICATION_PASSED_STATUS


def _noun(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else plural or f"{singular}s"


def row_evidence_roll_up(
    query_rows: Any, *, reference_exists: bool, failed_queries: int = 0, validation: Any = None
) -> tuple[str, str]:
    if qualification_failed(validation):
        return FAILED_VALIDATION_STATUS, f"qualification {qualification_status(validation)}"
    rows = _row_statuses(query_rows)
    failed = sum(1 for _, status, _, _ in rows if status == "FAILED")
    if failed:
        return FAILED_VALIDATION_STATUS, f"{failed} failed row-count {_noun(failed, 'check')}"
    if failed_queries > 0:
        return (
            PARTIAL_VALIDATION_STATUS,
            f"{failed_queries} failed measurement {_noun(failed_queries, 'query', 'queries')}",
        )
    if not rows:
        return NOT_VALIDATED_VALIDATION_STATUS, "no query rows to check"
    unvalidated = sum(1 for _, status, _, _ in rows if status == "UNVALIDATED")
    undocumented = sum(
        1
        for _, status, evidence, maintenance in rows
        if status not in {"PASSED", "UNVALIDATED"}
        and not (
            status == "SKIPPED"
            and (
                row_count_skip_is_documented(evidence, maintenance=maintenance)
                or (not reference_exists and str(evidence.get("warning") or "").startswith(NO_REFERENCE_REASON))
            )
        )
    )
    if (
        not unvalidated
        and not undocumented
        and any(measurement and status == "PASSED" for measurement, status, _, _ in rows)
    ):
        return PASSED_VALIDATION_STATUS, "row counts validated"
    if undocumented:
        return (
            NOT_VALIDATED_VALIDATION_STATUS,
            f"{undocumented} row {_noun(undocumented, 'count')} skipped without a documented reason",
        )
    if not reference_exists:
        return NO_REFERENCE_VALIDATION_STATUS, NO_REFERENCE_REASON
    if unvalidated:
        return NOT_VALIDATED_VALIDATION_STATUS, f"{unvalidated} unvalidated row {_noun(unvalidated, 'count')}"
    if any(
        status == "SKIPPED" and str(evidence.get("warning") or "").startswith(f"{REFERENCE_DATA_DIFFERS_REASON}:")
        for _, status, evidence, _ in rows
    ):
        return NO_REFERENCE_VALIDATION_STATUS, f"{NO_REFERENCE_REASON}; {REFERENCE_DATA_DIFFERS_REASON}"
    return NOT_VALIDATED_VALIDATION_STATUS, "no row count was checked"


def _query_row_failed(query: Any) -> bool:
    if not isinstance(query, dict):
        return False
    run_type = str(query.get("run_type") or "measurement").strip().lower()
    if run_type != "measurement":
        return False
    status = query.get("status")
    return status is not None and str(status).upper() not in {"SUCCESS", "SKIPPED"}


QUALIFICATION_FAILED_STATUS = "failed"
QUALIFICATION_ERROR_STATUS = "error"
QUALIFICATION_MATCH_VERDICT = "match"
QUALIFICATION_MISMATCH_VERDICT = "mismatch"
QUALIFICATION_CLASSIFIED_PREFIX = "classified:"
QUALIFICATION_DATABASE_NAME = re.compile(r"[^_]_qualification(?:_|$)")
QUALIFICATION_SCALE_FACTOR = 1.0
MAX_RUN_LEAD_SECONDS = 3600.0
EXPECTED_STATEMENT_COUNTS = {"tpch": 22, "tpcds": 103}
VALIDATION_BLOCK_KEYS = frozenset({"stream_checks", "qualification"})
RECEIPT_KEYS = frozenset(
    {
        "benchmark",
        "status",
        "specification",
        "parameters",
        "answers",
        "templates",
        "generator",
        "database",
        "identity",
        "started_at",
        "ended_at",
        "expected_statements",
        "statements",
        "totals",
        "run",
    }
)


def qualification_status_from_entries(expected: Sequence[str], entries: Sequence[tuple[str, str]]) -> str:
    if tuple(statement for statement, _ in entries) != tuple(expected):
        return QUALIFICATION_ERROR_STATUS
    verdicts = {verdict for _, verdict in entries}
    if QUALIFICATION_ERROR_STATUS in verdicts:
        return QUALIFICATION_ERROR_STATUS
    return (
        QUALIFICATION_PASSED_STATUS
        if all(
            verdict == QUALIFICATION_MATCH_VERDICT or verdict.startswith(QUALIFICATION_CLASSIFIED_PREFIX)
            for verdict in verdicts
        )
        else QUALIFICATION_FAILED_STATUS
    )


def is_qualification_database_name(name: str) -> bool:
    return QUALIFICATION_DATABASE_NAME.search(name) is not None


def as_aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.astimezone()


def _run_binding_holds(ended_at: Any, run: Any, run_id: str | None, run_timestamp: str | None) -> bool:
    if not isinstance(run, Mapping):
        return False
    lead = run.get("lead_seconds")
    if (
        not isinstance(lead, (int, float))
        or isinstance(lead, bool)
        or (run_id is not None and run.get("id") != run_id)
        or (run_timestamp is not None and run.get("timestamp") != run_timestamp)
    ):
        return False
    try:
        ended = as_aware(datetime.fromisoformat(ended_at))
        load_started = as_aware(datetime.fromisoformat(run["load_started_at"]))
        stamped = datetime.fromisoformat(run["timestamp"])
    except (KeyError, TypeError, ValueError):
        return False
    stamped = stamped if stamped.tzinfo else stamped.replace(tzinfo=load_started.tzinfo)
    recomputed = (load_started - ended).total_seconds()
    return 0 <= recomputed <= MAX_RUN_LEAD_SECONDS and load_started <= stamped and abs(recomputed - lead) <= 0.001


def qualification_receipt_problems(
    receipt: Any,
    *,
    benchmark_id: str | None = None,
    run_id: str | None = None,
    run_timestamp: str | None = None,
    platform: str | None = None,
) -> list[str]:
    if not isinstance(receipt, Mapping):
        return ["validation.qualification must be an object"]
    if set(receipt) != RECEIPT_KEYS:
        return [f"validation.qualification must hold exactly {sorted(RECEIPT_KEYS)}"]
    problems: list[str] = []
    benchmark = receipt["benchmark"]
    expected = receipt["expected_statements"]
    statements = receipt["statements"]
    if (
        not isinstance(benchmark, str)
        or not isinstance(expected, list)
        or not all(isinstance(item, str) for item in expected)
        or not isinstance(statements, list)
        or not all(
            isinstance(entry, Mapping)
            and isinstance(entry.get("statement"), str)
            and isinstance(entry.get("verdict"), str)
            for entry in statements
        )
    ):
        return ["validation.qualification.benchmark, expected_statements and statements must hold strings"]
    if benchmark_id is not None and benchmark != benchmark_id:
        problems.append(f"validation.qualification.benchmark {benchmark!r} is not this result's {benchmark_id!r}")
    if len(expected) != EXPECTED_STATEMENT_COUNTS.get(benchmark) or len(set(expected)) != len(expected):
        problems.append("validation.qualification.expected_statements does not list the benchmark's statements")
    entries = [(entry["statement"], entry["verdict"]) for entry in statements]
    if receipt["status"] != qualification_status_from_entries(expected, entries):
        problems.append("validation.qualification.status does not follow from its statements")
    try:
        if datetime.fromisoformat(receipt["ended_at"]) < datetime.fromisoformat(receipt["started_at"]):
            problems.append("validation.qualification ended before it started")
    except (TypeError, ValueError):
        problems.append("validation.qualification.started_at and ended_at must be ISO timestamps")
    database = receipt["database"]
    name = database.get("name") if isinstance(database, Mapping) else None
    if (
        not isinstance(name, str)
        or not is_qualification_database_name(name)
        or database.get("scale_factor") != QUALIFICATION_SCALE_FACTOR
    ):
        problems.append(
            f"validation.qualification.database must be the scale factor {QUALIFICATION_SCALE_FACTOR:g} "
            "database named with the token '<name>_qualification'"
        )
    run = receipt["run"]
    identity = receipt["identity"]
    if not _run_binding_holds(receipt["ended_at"], run, run_id, run_timestamp):
        problems.append("validation.qualification was not recorded by this run: its run id or times do not match")
    if platform is not None and (not isinstance(identity, Mapping) or identity.get("platform") != platform):
        problems.append("validation.qualification.identity.platform is not this result's platform")
    return problems
