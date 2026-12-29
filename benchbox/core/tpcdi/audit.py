from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchbox.core.results.tpcdi_audit import UNAUDITED_VALIDATION_STATUS
from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.appendix import (
    APPENDIX_FILES,
    AppendixSql,
    appendix_path,
    load_appendix_sql,
    receipt_sha256,
)
from benchbox.core.tpcdi.etl.render import execute_sql
from benchbox.core.tpcdi.etl.staging import execute_with_files
from benchbox.core.tpcdi.hooks import TPCDIRuntime, default_runtime
from benchbox.core.tpcdi.platform_profile import TPCDIPlatformProfile
from benchbox.core.tpcdi.sources.recount import recount_answer_key
from benchbox.utils.dialect_utils import union_branch_texts
from benchbox.utils.run_deadline import enter_run_phase

AUDIT_PHASE = "audit"
AUDIT_FILE_PATTERN = "*_audit.csv"
OK_RESULT = "OK"
FAILED_STATUS = "FAILED"
FINAL_BATCH = 3

_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_UNION = re.compile(r"\bunion\b", re.IGNORECASE)
_TEST_NAME = re.compile(r"^\s*select\s+'([^']+)'", re.IGNORECASE)
_WHOLE_RUN = re.compile(r"^\s*select\s+'[^']+'(?:\s+as\s+\w+)?\s*,\s*NULL\b", re.IGNORECASE)
_BATCH_COUNT = re.compile(
    r"\(\s*select\s+(?:max|count)\(\s*(?:distinct\s+)?BatchID\s*\)[^()]*\)\s*=\s*[34]\b", re.IGNORECASE
)
_SUMMED = re.compile(
    r"sum\(\s*Value\s*\)\s+from\s+Audit\s+where\s+DataSet\s*=\s*'(\w+)'\s+and\s+Attribute\s*=\s*'(\w+)'\s*\)",
    re.IGNORECASE,
)
_OUTER_OPEN = re.compile(r"^\s*select\s+\*\s+from\s*\(", re.IGNORECASE)
_OUTER_CLOSE = re.compile(r"\)\s*q\s+order\s+by\s+Test\s*,\s*Batch\s*$", re.IGNORECASE)
_LINE_COMMENT = re.compile(r"--[^\n]*")
_FIRST_ROW = re.compile(
    r"^\s*select\s+'([^']+)'\s*(\|\|\s*MessageSource\s*)?(?:as\s+\w+\s*)?,\s*(NULL|\d+|BatchID)\b", re.IGNORECASE
)
_BATCH_LIST = re.compile(r"BatchID\s+in\s*\(([\d,\s]+)\)", re.IGNORECASE)
_MESSAGE_BATCHES = re.compile(r"from\s+DImessages\s+a\b", re.IGNORECASE)
_MESSAGE_SOURCE = re.compile(r"'(\w+)'\s+as\s+MessageSource\s*,\s*'([^']+)'\s+as\s+MessageText", re.IGNORECASE)
_SOURCED_FAMILIES = {
    "Batch row count: ": (("validation", "Row count"),),
    "Batch joined row count: ": (("validation", "Row count joined"),),
    "Data visibility row counts: ": (("visibility_1", "Row count"), ("visibility_2", "Row count")),
    "Data visibility joined row counts: ": (("visibility_1", "Row count joined"),),
}
MESSAGE_BATCHES = tuple(range(FINAL_BATCH + 1))

AUDIT_FILES = """
read_csv(
  $paths,
  header = true,
  columns = {'DataSet': 'VARCHAR', 'BatchID': 'VARCHAR', 'Date': 'VARCHAR', 'Attribute': 'VARCHAR',
             'Value': 'VARCHAR', 'DValue': 'VARCHAR'}
)
"""

AUDIT_SQL = {
    "load_audit": f"""
INSERT INTO Audit
SELECT
  trim(DataSet),
  CAST(nullif(trim(BatchID), '') AS INTEGER),
  CAST(nullif(trim(Date), '') AS DATE),
  trim(Attribute),
  CAST(nullif(trim(Value), '') AS BIGINT),
  TRY_CAST(nullif(trim(DValue), '') AS DECIMAL(15, 5))
FROM {AUDIT_FILES}
""",
    "dvalues_not_stored": f"""
SELECT trim(DataSet), CAST(nullif(trim(BatchID), '') AS INTEGER), trim(Attribute), trim(DValue)
FROM {AUDIT_FILES}
WHERE nullif(trim(DValue), '') IS NOT NULL AND TRY_CAST(trim(DValue) AS DECIMAL(15, 5)) IS NULL
ORDER BY 1, 2, 3
""",
    "correct_value": (
        "UPDATE Audit SET Value = $value WHERE DataSet = $data_set AND BatchID = $batch AND Attribute = $attribute"
    ),
    "attributes_in_later_batches": "SELECT DISTINCT DataSet, Attribute FROM Audit WHERE BatchID > $latest_batch",
}


@dataclass(frozen=True)
class AuditTestSpec:
    name: str
    per_batch: bool
    counts_every_batch: bool
    summed: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class AuditResult:
    test: str
    batch: int | None
    result: str
    description: str
    evaluable: bool


@dataclass(frozen=True)
class AuditOutcome:
    results: tuple[AuditResult, ...]
    corrections: tuple[dict[str, Any], ...]
    dvalues_not_stored: tuple[dict[str, Any], ...]
    appendix_sha256: str
    pre_steps: tuple[dict[str, Any], ...]
    latest_batch: int
    executed_sql_sha256: str
    modifications: tuple[str, ...] = ()

    @property
    def failures(self) -> tuple[AuditResult, ...]:
        return tuple(result for result in self.results if result.evaluable and result.result != OK_RESULT)

    @property
    def excluded_tests(self) -> tuple[str, ...]:
        return tuple(sorted({result.test for result in self.results if not result.evaluable and result.batch is None}))

    @property
    def status(self) -> str:
        return FAILED_STATUS if self.failures else UNAUDITED_VALIDATION_STATUS

    def as_block(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "latest_batch": self.latest_batch,
            "appendix_sha256": self.appendix_sha256,
            "executed_sql_sha256": self.executed_sql_sha256,
            "pre_steps": list(self.pre_steps),
            "answer_key_corrections": list(self.corrections),
            "dvalues_not_stored": list(self.dvalues_not_stored),
            "excluded_tests": list(self.excluded_tests),
            "tests": [
                {
                    "test": result.test,
                    "batch": result.batch,
                    "result": result.result,
                    "description": result.description,
                    "evaluable": result.evaluable,
                }
                for result in self.results
            ],
        }


def audit_test_specs(text: str | None = None) -> dict[str, AuditTestSpec]:
    source = text if text is not None else appendix_path("audit").read_text(encoding="utf-8")
    specs: dict[str, AuditTestSpec] = {}
    for block in _UNION.split(_COMMENT.sub("", source)):
        named = _TEST_NAME.search(block)
        if named is None:
            continue
        whole_run = _WHOLE_RUN.search(block) is not None
        specs[named.group(1)] = AuditTestSpec(
            name=named.group(1),
            per_batch=not whole_run,
            counts_every_batch=whole_run and _BATCH_COUNT.search(block) is not None,
            summed=tuple(_SUMMED.findall(block)) if whole_run else (),
        )
    return specs


def _without_comments(text: str) -> str:
    return _LINE_COMMENT.sub("", _COMMENT.sub("", text))


def _sourced_names(prefix: str, texts: Mapping[str, str]) -> list[str]:
    families = _SOURCED_FAMILIES.get(prefix)
    if families is None:
        raise ValueError(f"unrecognised message-source audit test: {prefix!r}")
    names = {
        f"{prefix}{source}"
        for file, wanted in families
        for source, message in _MESSAGE_SOURCE.findall(_without_comments(texts[file]))
        if message == wanted
    }
    if not names:
        raise ValueError(f"no message sources found for audit test family {prefix!r}")
    return sorted(names)


def audit_inventory(sql: Mapping[str, str] | None = None) -> dict[str, list[int | None]]:
    texts = (
        sql if sql is not None else {name: appendix_path(name).read_text(encoding="utf-8") for name in APPENDIX_FILES}
    )
    audit = _OUTER_CLOSE.sub("", _OUTER_OPEN.sub("", _without_comments(texts["audit"]), count=1).strip())
    rows: dict[str, set[int | None]] = {}
    for block in _UNION.split(audit):
        first = _FIRST_ROW.match(block)
        if first is None:
            raise ValueError(f"unrecognised audit test: {block.strip()[:80]!r}")
        name, sourced, batch = first.groups()
        if batch.upper() == "NULL":
            batches: list[int | None] = [None]
        elif batch.isdigit():
            batches = [int(batch)]
        elif listed := _BATCH_LIST.findall(block):
            batches = [int(number) for number in listed[-1].replace(" ", "").split(",")]
        elif _MESSAGE_BATCHES.search(block):
            batches = list(MESSAGE_BATCHES)
        else:
            raise ValueError(f"unrecognised batches for audit test {name!r}")
        for test in _sourced_names(name, texts) if sourced else [name]:
            rows.setdefault(test, set()).update(batches)
    return {
        test: sorted(batches, key=lambda number: (number is not None, number or 0))
        for test, batches in sorted(rows.items())
    }


def is_evaluable(spec: AuditTestSpec | None, batch: int | None, latest_batch: int, later: set[tuple[str, str]]) -> bool:
    if spec is None:
        return True
    if spec.per_batch:
        return batch is not None and batch <= latest_batch
    if spec.counts_every_batch:
        return latest_batch == FINAL_BATCH
    return not any(summed in later for summed in spec.summed)


def load_audit_table(
    connection: Any, staging_dir: Path | str, runtime: TPCDIRuntime | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    runtime = runtime or default_runtime()
    paths = {"paths": [str(path) for path in sorted(Path(staging_dir).rglob(AUDIT_FILE_PATTERN))]}
    if not paths["paths"]:
        raise FileNotFoundError(f"No {AUDIT_FILE_PATTERN} files under {staging_dir}")
    not_stored = [
        {"data_set": data_set, "batch": batch, "attribute": attribute, "dvalue": dvalue}
        for data_set, batch, attribute, dvalue in execute_with_files(
            connection, runtime, "audit_dvalues", AUDIT_SQL["dvalues_not_stored"], paths, fetch=True
        )
    ]
    execute_with_files(connection, runtime, "audit_load", AUDIT_SQL["load_audit"], paths)
    corrections = []
    for difference in recount_answer_key(staging_dir):
        execute_sql(
            connection,
            AUDIT_SQL["correct_value"],
            runtime,
            {
                "value": difference.recount_value,
                "data_set": difference.data_set,
                "batch": difference.batch,
                "attribute": difference.attribute,
            },
        )
        corrections.append(difference.as_record())
    return corrections, not_stored


def audit_statements(profile: TPCDIPlatformProfile, appendix: AppendixSql | None = None) -> list[str]:
    appendix = appendix or load_appendix_sql("audit", profile=profile)
    statements = appendix.statements()
    if not profile.split_audit:
        return statements
    (statement,) = statements
    return union_branch_texts(statement, profile.dialect)


def run_audit(
    connection: Any, staging_dir: Path | str, *, latest_batch: int, runtime: TPCDIRuntime | None = None
) -> AuditOutcome:
    runtime = runtime or default_runtime()
    enter_run_phase(AUDIT_PHASE)
    step_timings.close_phase("after_load")
    with step_timings.step("audit_load"), step_timings.timed("preparation"):
        corrections, not_stored = load_audit_table(connection, staging_dir, runtime)
    appendix = load_appendix_sql("audit", profile=runtime.profile)
    executed = audit_statements(runtime.profile, appendix)
    session = runtime.hooks.audit_session(connection)
    fetched = []
    try:
        for index, statement in enumerate(executed):
            with step_timings.step(f"audit statement {index}"), step_timings.timed("audit") as entry:
                fetched.append(runtime.hooks.execute(session, statement).fetchall())
            if runtime.profile.split_audit and fetched[-1]:
                entry["step"] = f"audit statement {index}: {fetched[-1][0][0]}"
    finally:
        if session is not connection:
            session.close()
    if runtime.profile.split_audit:
        rows = list(dict.fromkeys(tuple(row) for part in fetched for row in part))
    else:
        rows = fetched[-1]
    specs = audit_test_specs()
    with step_timings.step("attributes_in_later_batches"), step_timings.timed("audit"):
        later = {
            (data_set, attribute)
            for data_set, attribute in execute_sql(
                connection, AUDIT_SQL["attributes_in_later_batches"], runtime, {"latest_batch": latest_batch}
            ).fetchall()
        }
    step_timings.close_phase("audit")
    results = tuple(
        AuditResult(
            test=test,
            batch=batch,
            result=result,
            description=description,
            evaluable=is_evaluable(specs.get(test), batch, latest_batch, later),
        )
        for test, batch, result, description in sorted(rows, key=lambda row: (row[0], row[1] is not None, row[1] or 0))
    )
    return AuditOutcome(
        results=results,
        corrections=tuple(corrections),
        dvalues_not_stored=tuple(not_stored),
        appendix_sha256=appendix.stored_sha256,
        pre_steps=tuple(
            {"token": step.token, "replacement": step.replacement, "occurrences": step.occurrences}
            for step in appendix.pre_steps
        ),
        latest_batch=latest_batch,
        executed_sql_sha256=receipt_sha256(executed, runtime.profile),
        modifications=runtime.profile.approved_modifications,
    )
