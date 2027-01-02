from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchbox.core.results.query_status import (
    QUALIFICATION_CLASSIFIED_PREFIX as CLASSIFIED_PREFIX,
    QUALIFICATION_ERROR_STATUS as ERROR,
    QUALIFICATION_MATCH_VERDICT as MATCH,
    QUALIFICATION_MISMATCH_VERDICT as MISMATCH,
    as_aware,
    qualification_status_from_entries,
)

_OMITTED_WHEN_ABSENT = frozenset({"comparison_detail", "submitted_sql_sha256"})


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def statement_verdict(status: str, classification: dict[str, Any], failures: list[str]) -> str:
    if not failures:
        if classification["state"] == "strict":
            return MATCH
        return CLASSIFIED_PREFIX + "+".join(classification["classes"])
    return ERROR if status == ERROR else MISMATCH


def bind_receipt(
    receipt: dict[str, Any], *, run_id: str, run_timestamp: datetime, load_started_at: datetime, platform: str
) -> dict[str, Any]:
    load_start = as_aware(load_started_at)
    lead = (load_start - datetime.fromisoformat(receipt["ended_at"])).total_seconds()
    return {
        **receipt,
        "identity": {**receipt["identity"], "platform": platform},
        "run": {
            "id": run_id,
            "timestamp": run_timestamp.isoformat(),
            "load_started_at": load_start.isoformat(),
            "lead_seconds": round(lead, 3),
        },
    }


@dataclass(frozen=True)
class StatementResult:
    statement: str
    sql_sha256: str
    rows: int | None
    expected_rows: int | None
    verdict: str
    seconds: float
    detail: str | None = None
    comparison_detail: str | None = None
    submitted_sql_sha256: str | None = None


@dataclass(frozen=True)
class QualificationReceipt:
    benchmark: str
    specification: dict[str, Any]
    parameters: dict[str, Any]
    answers: dict[str, Any]
    generator: dict[str, Any]
    database: dict[str, Any]
    identity: dict[str, Any]
    expected_statements: tuple[str, ...]
    statements: tuple[StatementResult, ...]
    started_at: str
    ended_at: str
    templates: dict[str, str] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return qualification_status_from_entries(
            self.expected_statements, [(entry.statement, entry.verdict) for entry in self.statements]
        )

    @property
    def totals(self) -> dict[str, int]:
        counts = Counter(
            CLASSIFIED_PREFIX.rstrip(":") if entry.verdict.startswith(CLASSIFIED_PREFIX) else entry.verdict
            for entry in self.statements
        )
        return {
            "statements": len(self.expected_statements),
            "executed": len(self.statements),
            "match": counts[MATCH],
            "classified": counts[CLASSIFIED_PREFIX.rstrip(":")],
            "mismatch": counts[MISMATCH],
            "error": counts[ERROR],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark": self.benchmark,
            "status": self.status,
            "specification": self.specification,
            "parameters": self.parameters,
            "answers": self.answers,
            "templates": self.templates,
            "generator": self.generator,
            "database": self.database,
            "identity": self.identity,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "expected_statements": list(self.expected_statements),
            "statements": [
                {
                    key: value
                    for key, value in asdict(entry).items()
                    if key not in _OMITTED_WHEN_ABSENT or value is not None
                }
                for entry in self.statements
            ],
            "totals": self.totals,
        }
