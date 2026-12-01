from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
MATCH = "match"
MISMATCH = "mismatch"
CLASSIFIED_PREFIX = "classified:"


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


@dataclass(frozen=True)
class StatementResult:
    statement: str
    sql_sha256: str
    rows: int | None
    expected_rows: int | None
    verdict: str
    seconds: float
    detail: str | None = None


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
        if tuple(entry.statement for entry in self.statements) != self.expected_statements:
            return ERROR
        verdicts = {entry.verdict for entry in self.statements}
        if ERROR in verdicts:
            return ERROR
        return FAILED if MISMATCH in verdicts else PASSED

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
            "statements": [asdict(entry) for entry in self.statements],
            "totals": self.totals,
        }
