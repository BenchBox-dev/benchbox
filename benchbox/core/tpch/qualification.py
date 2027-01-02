from __future__ import annotations

import json
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from benchbox.core.expected_results.loader import _find_tpch_answers_dir, parse_tpch_answer_values
from benchbox.core.qualification.execution import Executor, Prepare, prepared_submission, submit_unchanged
from benchbox.core.qualification.receipt import (
    MATCH,
    MISMATCH,
    QualificationReceipt,
    StatementResult,
    sha256_file,
    sha256_text,
    statement_verdict,
    utc_now,
)
from benchbox.utils.clock import elapsed_seconds, mono_time

_INPUTS = Path(__file__).with_name("qualification_inputs.json")
EXACT = "exact"
SUM = "sum"
RATIO = "ratio"
SUM_RATIO = "sum_ratio"
SUM_TOLERANCE = Decimal(100)
RATIO_TOLERANCE = Decimal("0.01")
STATEMENTS = tuple(str(number) for number in range(1, 23))

_E, _S, _R = EXACT, SUM, RATIO
COLUMN_KINDS: dict[int, tuple[str, ...]] = {
    1: (_E, _E, _E, _S, _S, _S, _R, _R, _R, _E),
    2: (_E,) * 8,
    3: (_E, _S, _E, _E),
    4: (_E, _E),
    5: (_E, _S),
    6: (_S,),
    7: (_E, _E, _E, _S),
    8: (_E, _R),
    9: (_E, _E, _S),
    10: (_E, _E, _S, _E, _E, _E, _E, _E),
    11: (_E, _S),
    12: (_E, _E, _E),
    13: (_E, _E),
    14: (_R,),
    15: (_E, _E, _E, _E, _S),
    16: (_E, _E, _E, _E),
    17: (SUM_RATIO,),
    18: (_E, _E, _E, _E, _E, _E),
    19: (_S,),
    20: (_E, _E),
    21: (_E, _E),
    22: (_E, _E, _S),
}


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(value)


def _printed_decimal(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime) and value.time() == time.min:
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def cell_matches(actual: Any, printed: str, kind: str) -> bool:
    expected = _printed_decimal(printed)
    number = _decimal(actual)
    if expected is None or number is None:
        return _text(actual) == printed
    if kind in (SUM, SUM_RATIO):
        if abs(number - expected) > SUM_TOLERANCE:
            return False
        if kind == SUM:
            return True
    if kind in (RATIO, SUM_RATIO):
        rounded = number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return abs(rounded - expected) <= abs(expected) * RATIO_TOLERANCE
    return number == expected


def compare_answer(query: int, rows: list[tuple[Any, ...]], answer_rows: tuple[tuple[str, ...], ...]) -> dict[str, Any]:
    kinds = COLUMN_KINDS[query]
    result: dict[str, Any] = {"rows": len(rows), "expected_rows": len(answer_rows)}
    if len(rows) != len(answer_rows):
        return {**result, "status": MISMATCH, "detail": f"Q{query}: {len(rows)} rows, expected {len(answer_rows)}"}
    for number, (row, printed) in enumerate(zip(rows, answer_rows, strict=True), start=1):
        if len(row) != len(kinds):
            return {**result, "status": MISMATCH, "detail": f"Q{query}: {len(row)} columns, expected {len(kinds)}"}
        for index, (value, text, kind) in enumerate(zip(row, printed, kinds, strict=True)):
            if not cell_matches(value, text, kind):
                detail = f"Q{query} row {number} column {index + 1}: {value!r} vs {text!r} ({kind})"
                return {**result, "status": MISMATCH, "detail": detail}
    return {**result, "status": MATCH}


def qualify_tpch(
    execute: Executor,
    dialect: str,
    database: dict[str, Any],
    identity: dict[str, Any],
    answers_dir: Path | None = None,
    backend: str | None = None,
    backend_version: str | None = None,
    prepare: Prepare | None = submit_unchanged,
) -> QualificationReceipt:
    from benchbox.core.tpch.benchmark import TPCHBenchmark
    from benchbox.core.tpch.queries import QGenBinary
    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, manifest_backend_name, resolve_bound_backend
    from benchbox.utils.native_datagen import bind_datagen_backend

    started_at = utc_now()
    pinned = json.loads(_INPUTS.read_text(encoding="utf-8"))
    directory = answers_dir if answers_dir is not None else _find_tpch_answers_dir()
    answers = {}
    for name, digest in pinned["answers"].items():
        if sha256_file(directory / name) != digest:
            raise ValueError(f"TPC-H answer hash differs: {name}")
        answers[name] = parse_tpch_answer_values(directory / name)
    benchmark = TPCHBenchmark(scale_factor=1.0)
    if backend is not None:
        bind_datagen_backend(benchmark, backend, backend_version)
    if manifest_backend_name(resolve_bound_backend(benchmark).name) == NATIVE_BACKEND_NAME:
        from benchbox.core.tpch.native_qgen import NativeQGen
        from benchbox.utils.native_datagen import load_benchbox_datagen

        templates_dir = NativeQGen().templates_dir
        generator = {"backend": NATIVE_BACKEND_NAME, "version": str(load_benchbox_datagen().__version__)}
        parameter_source = f"{NATIVE_BACKEND_NAME} default substitution parameters"
    else:
        qgen = QGenBinary()
        templates_dir = qgen.templates_dir
        generator = {"backend": "legacy", "qgen": sha256_file(Path(qgen.qgen_path))}
        parameter_source = "qgen -d"
    for name, digest in pinned["templates"].items():
        if sha256_file(templates_dir / name) != digest:
            raise ValueError(f"TPC-H template hash differs: {name}")
    results = []
    for statement in STATEMENTS:
        number = int(statement)
        sql = benchmark.get_query(number, scale_factor=1.0, dialect=dialect)
        sql_hash = sha256_text(sql)
        submitted_hash = None
        answer = answers[f"q{number}.out"]
        started = mono_time()
        try:
            submitted, submitted_hash = prepared_submission(sql, prepare)
            started = mono_time()
            _, rows = execute(submitted)
            comparison = compare_answer(number, rows, answer.rows)
        except Exception as exc:
            results.append(
                StatementResult(
                    statement,
                    sql_hash,
                    None,
                    len(answer.rows),
                    "error",
                    elapsed_seconds(started),
                    str(exc),
                    submitted_sql_sha256=submitted_hash,
                )
            )
            continue
        failures = [comparison["detail"]] if comparison["status"] != MATCH else []
        results.append(
            StatementResult(
                statement,
                sql_hash,
                comparison["rows"],
                comparison["expected_rows"],
                statement_verdict("mismatch", {"state": "strict"}, failures),
                elapsed_seconds(started),
                comparison.get("detail"),
                submitted_sql_sha256=submitted_hash,
            )
        )
    return QualificationReceipt(
        benchmark="tpch",
        specification={**pinned["specification"], "parameters": parameter_source},
        parameters={"source": parameter_source, "scale_factor": 1.0},
        answers={"manifest_sha256": sha256_file(_INPUTS), "files": pinned["answers"]},
        templates=pinned["templates"],
        generator=generator,
        database=database,
        identity={"dialect": dialect, **identity},
        expected_statements=STATEMENTS,
        statements=tuple(results),
        started_at=started_at,
        ended_at=utc_now(),
    )
