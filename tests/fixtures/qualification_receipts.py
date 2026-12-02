from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from benchbox.core.qualification.receipt import (
    MATCH,
    QualificationReceipt,
    StatementResult,
    bind_receipt,
)
from benchbox.core.results.query_status import EXPECTED_STATEMENT_COUNTS

ENDED_AT = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
LOAD_STARTED_AT = ENDED_AT + timedelta(seconds=2)
RUN_TIMESTAMP = ENDED_AT + timedelta(seconds=10)


def make_receipt(
    benchmark: str = "tpch",
    *,
    verdicts: dict[str, str] | None = None,
    run_id: str = "run-1",
    run_timestamp: datetime = RUN_TIMESTAMP,
    load_started_at: datetime = LOAD_STARTED_AT,
    platform: str = "PlatformA",
    database_name: str = "tpch_qualification_sf1",
) -> dict[str, Any]:
    expected = tuple(str(number) for number in range(1, EXPECTED_STATEMENT_COUNTS[benchmark] + 1))
    statements = tuple(
        StatementResult(name, "0" * 64, 1, 1, (verdicts or {}).get(name, MATCH), 0.1) for name in expected
    )
    receipt = QualificationReceipt(
        benchmark,
        {"name": "specification"},
        {},
        {},
        {},
        {"name": database_name, "scale_factor": 1.0},
        {"dialect": "ansi", "execution": "sql"},
        expected,
        statements,
        (ENDED_AT - timedelta(seconds=30)).isoformat(),
        ENDED_AT.isoformat(),
    )
    return bind_receipt(
        receipt.to_dict(),
        run_id=run_id,
        run_timestamp=run_timestamp,
        load_started_at=load_started_at,
        platform=platform,
    )
