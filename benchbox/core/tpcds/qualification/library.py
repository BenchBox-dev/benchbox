from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from decimal import ROUND_HALF_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from benchbox.core.expected_results.loader import TpcdsAnswerBlock, parse_tpcds_answer_values
from benchbox.core.qualification.execution import (
    Executor,
    Prepare,
    infer_result_type,
    prepared_submission,
    submit_unchanged,
)
from benchbox.core.qualification.receipt import (
    QualificationReceipt,
    StatementResult,
    sha256_file,
    sha256_text,
    statement_verdict,
    utc_now,
)
from benchbox.core.tpcds.qualification.classification import (
    CHAR_PADDING,
    DISPLAY_PRECISION,
    FLOAT_DETAIL,
    HALF_BOUNDARY_ROUNDING,
    KNOWN,
    MALFORMED_OFFICIAL_ANSWER,
    NULL_ORDER_VARIANT,
    RETURNS_DIFFERENCE,
    ROW_WIDTH_ERROR,
    TIED_ORDER,
    KnownDifference,
    printed_classification,
    printed_verdict,
    rows_digest,
)
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import translate_sql_query, translate_sql_type

_INPUTS = Path(__file__).with_name("inputs.json")
_PARAMETERS = Path(__file__).parents[1] / "dataframe_queries" / "qualification_values.json"
_MULTIPART = {14, 23, 24, 39}
STATEMENTS = tuple(str(n) + suffix for n in range(1, 100) for suffix in (("a", "b") if n in _MULTIPART else ("",)))


sha256 = sha256_file


def parameter_hash(values: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def qualification_parameters(path: Path = _PARAMETERS, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    inputs = manifest if manifest is not None else json.loads(_INPUTS.read_text(encoding="utf-8"))
    if sha256(path) != inputs["parameters_sha256"]:
        raise ValueError("Qualification parameter file differs from the pinned specification values")
    document = json.loads(path.read_text(encoding="utf-8"))
    if set(document["values"]) != {str(n) for n in range(1, 100)}:
        raise ValueError("Qualification parameter inventory must contain exactly queries 1 through 99")
    if document["not_in_template"] != {"71": ["MANAGER.01"]}:
        raise ValueError("Unknown qualification template exception")
    receipt = inputs["specification_audit"]
    if receipt["queries"] != 99 or receipt["canonical_values_sha256"] != parameter_hash(document["values"]):
        raise ValueError("Qualification values differ from the complete Appendix B audit")
    if set(receipt["query_pdf_pages"]) != set(document["values"]):
        raise ValueError("Incomplete specification audit provenance")
    return document


def _unwrap_q17_answer(answer: dict[str, Any]) -> dict[str, Any]:
    columns = answer["columns"]
    rows = answer["rows"]
    if (
        answer["sha256"] != KNOWN["17"].answer_sha256
        or len(columns) != KNOWN["17"].official_columns
        or len(rows) != 2
        or any(len(row) != len(columns) for row in rows)
    ):
        raise ValueError("Unexpected Q17 answer shape or hash")
    first, continuation = rows
    return_columns = columns[8].split()
    catalog_quantities = (continuation[1] or "").split()
    if (
        return_columns != ["STORE_RETURNS_QUANTITYAV", "STORE_RETURNS_QUANTITYSTDEV"]
        or len(catalog_quantities) != 2
        or any(value is not None for value in first[11:])
        or any(value is not None for value in continuation[:1] + continuation[2:])
    ):
        raise ValueError("Unexpected Q17 wrapped catalog quantities")
    return {
        **answer,
        "columns": (*columns[:8], *return_columns, *columns[9:]),
        "rows": ((*first[:11], *catalog_quantities, None, None),),
    }


def mapped_blocks(
    query: int, blocks: tuple[TpcdsAnswerBlock, ...], inputs: dict[str, Any]
) -> tuple[TpcdsAnswerBlock, ...]:
    if str(query) in inputs["block_rows"]:
        if [len(block.rows) for block in blocks] != inputs["block_rows"][str(query)]:
            raise ValueError(f"Q{query}: unknown official block shape")
        if len({block.columns for block in blocks}) != 1:
            raise ValueError(f"Q{query}: inconsistent columns across official blocks")
    if query == 98:
        blocks = (TpcdsAnswerBlock(blocks[0].columns, tuple(row for block in blocks for row in block.rows)),)
    expected = 2 if query in _MULTIPART else 1
    if len(blocks) != expected:
        raise ValueError(f"Q{query}: expected {expected} statement blocks, found {len(blocks)}")
    return blocks


def official_inventory(directory: Path, inputs: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    names = {path.name for path in directory.glob("*.ans")}
    if names != set(inputs["answers"]):
        raise ValueError(
            f"Official answer inventory differs: missing={sorted(set(inputs['answers']) - names)}, extra={sorted(names - set(inputs['answers']))}"
        )
    result: dict[str, list[dict[str, Any]]] = {query: [] for query in STATEMENTS}
    for number in range(1, 100):
        available = [
            name for name in (f"{number}.ans", f"{number}_NULLS_FIRST.ans", f"{number}_NULLS_LAST.ans") if name in names
        ]
        if not available:
            raise ValueError(f"Q{number}: missing official answer")
        for name in available:
            pin = inputs["answers"][name]
            if sha256(directory / name) != pin["sha256"]:
                raise ValueError(f"Official answer hash differs: {name}")
            raw = parse_tpcds_answer_values(directory / name)
            blocks = mapped_blocks(number, raw, inputs)
            for index, block in enumerate(blocks):
                query = str(number) + ("ab"[index] if number in _MULTIPART else "")
                result[query].append(
                    {
                        "file": name,
                        "sha256": pin["sha256"],
                        "null_tokens": pin["null_tokens"],
                        "raw_blocks": len(raw),
                        "columns": block.columns,
                        "rows": block.rows,
                        "null_order": "first" if "FIRST" in name else "last" if "LAST" in name else "unspecified",
                    }
                )
    if set(result) != set(STATEMENTS) or any(not values for values in result.values()):
        raise ValueError("Official answers do not cover all 103 statements")
    return result


def convert_cell(text: str | None, sql_type: str, null_tokens: list[str]) -> Any:
    if text is None or text in null_tokens:
        return None
    kind = sql_type.upper().partition("(")[0].strip()
    if kind in {"VARCHAR", "CHAR", "TEXT", "STRING"}:
        return text
    if kind == "DECIMAL":
        value = Decimal(text)
        if not value.is_finite():
            raise ValueError(f"Nonfinite DECIMAL answer: {text!r}")
        return value
    if kind in {
        "TINYINT",
        "SMALLINT",
        "INT",
        "INTEGER",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
        "UHUGEINT",
    }:
        if not re.fullmatch(r"[+-]?\d+", text):
            raise ValueError(f"Invalid integer answer: {text!r}")
        return int(text)
    if kind in {"FLOAT", "DOUBLE", "REAL"}:
        return float(text)
    if kind == "DATE":
        return date.fromisoformat(text)
    if kind.startswith("TIMESTAMP"):
        return datetime.fromisoformat(text)
    if kind == "BOOLEAN" and text.lower() in {"true", "false"}:
        return text.lower() == "true"
    raise ValueError(f"Unsupported official answer conversion: {sql_type!r}, {text!r}")


def convert_rows(answer: dict[str, Any], sql_types: list[str]) -> list[tuple[Any, ...]]:
    if len(answer["columns"]) != len(sql_types):
        raise ValueError(ROW_WIDTH_ERROR)
    if any(len(row) != len(sql_types) for row in answer["rows"]):
        raise ValueError("Malformed official row width")
    return [
        tuple(convert_cell(cell, kind, answer["null_tokens"]) for cell, kind in zip(row, sql_types))
        for row in answer["rows"]
    ]


def _rounding_allowed(entry: KnownDifference | None, index: int, value: Any, sql_type: str) -> bool:
    if entry is None:
        return True
    if entry.display_columns is not None and index not in entry.display_columns:
        return False
    if entry.print_width is None or not _is_number(value):
        return True
    scale = re.fullmatch(r"DECIMAL\(\d+,\s*(\d+)\)", sql_type.upper())
    if scale is None:
        return False
    full = Decimal(str(value)).quantize(Decimal(1).scaleb(-int(scale[1])), ROUND_HALF_UP)
    return len(format(full, "f")) > entry.print_width


def display_rounded(
    actual: list[tuple[Any, ...]],
    answer: dict[str, Any],
    sql_types: list[str],
    entry: KnownDifference | None = None,
) -> list[tuple[Any, ...]]:
    if len(actual) != len(answer["rows"]):
        return actual
    return [
        tuple(
            _display_cell(value, text, kind, answer["null_tokens"])
            if _rounding_allowed(entry, index, value, kind)
            else value
            for index, (value, text, kind) in enumerate(zip(row, printed, sql_types, strict=True))
        )
        for row, printed in zip(actual, answer["rows"], strict=True)
    ]


def _display_cell(value: Any, text: str | None, sql_type: str, null_tokens: list[str]) -> Any:
    if text is None or text in null_tokens or isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return value
    if not sql_type.upper().startswith(("DECIMAL", "DOUBLE", "FLOAT", "REAL")):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return value
    try:
        printed = Decimal(text)
    except InvalidOperation:
        return value
    if not printed.is_finite():
        return value
    exponent = printed.as_tuple().exponent
    if not isinstance(exponent, int):
        return value
    step = Decimal(1).scaleb(exponent)
    actual = Decimal(str(value))
    if printed in {actual.quantize(step, ROUND_HALF_UP), actual.quantize(step, ROUND_HALF_EVEN)}:
        return convert_cell(text, sql_type, null_tokens)
    return value


_HALF_BOUNDARY_RELATIVE = Decimal("1e-12")
_FLOAT_DETAIL_RELATIVE = Decimal("1e-8")
_CHAR_PADDING_WIDTH = 30


def _printed_step(text: str) -> tuple[Decimal, Decimal] | None:
    try:
        printed = Decimal(text)
    except InvalidOperation:
        return None
    exponent = printed.as_tuple().exponent
    if not printed.is_finite() or not isinstance(exponent, int):
        return None
    return printed, Decimal(1).scaleb(exponent)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) and math.isfinite(value)


def _half_boundary_cell(value: Any, text: str | None, sql_type: str, null_tokens: list[str]) -> Any:
    if (
        text is None
        or text in null_tokens
        or not _is_number(value)
        or not sql_type.upper().startswith(("DECIMAL(", "DOUBLE"))
    ):
        return value
    parsed = _printed_step(text)
    if parsed is None:
        return value
    printed, step = parsed
    actual = Decimal(str(value))
    if abs(abs(actual - printed) - step / 2) <= _HALF_BOUNDARY_RELATIVE * max(abs(actual), Decimal(1)):
        return convert_cell(text, sql_type, null_tokens)
    return value


def _float_detail_cell(value: Any, text: str | None, sql_type: str, null_tokens: list[str]) -> Any:
    if text is None or text in null_tokens or not _is_number(value) or not sql_type.upper().startswith("DOUBLE"):
        return value
    parsed = _printed_step(text)
    if parsed is None or parsed[0] == 0:
        return value
    printed = parsed[0]
    if abs(Decimal(str(value)) - printed) <= _FLOAT_DETAIL_RELATIVE * abs(printed):
        return convert_cell(text, sql_type, null_tokens)
    return value


def _char_padding_cell(value: Any, text: str | None) -> Any:
    if not isinstance(value, str) or text is None or ", " not in value:
        return value
    last, first = value.split(", ", 1)
    if text.rstrip() == f"{last.ljust(_CHAR_PADDING_WIDTH)}, {first}".rstrip():
        return text
    return value


def _half_up_ratio_cell(row: tuple[Any, ...], text: str | None, ratio: tuple[int, int, int, int]) -> Any:
    target, numerator, denominator, places = ratio
    actual = row[target]
    dividend, divisor = row[numerator], row[denominator]
    if text is None or not (_is_number(actual) and _is_number(dividend) and _is_number(divisor)) or not divisor:
        return actual
    step = Decimal(1).scaleb(-places)
    ratio_value = Decimal(str(dividend)) / Decimal(str(divisor))
    half_up = ratio_value.quantize(step, ROUND_HALF_UP)
    half_down = ratio_value.quantize(step, ROUND_HALF_DOWN)
    parsed = _printed_step(text)
    if half_up == half_down or parsed is None or parsed[0] != half_up:
        return actual
    if abs(Decimal(str(actual)) - half_down) <= _HALF_BOUNDARY_RELATIVE * step:
        return float(half_up)
    return actual


def _tie_distance(actual: tuple[Any, ...], expected: tuple[Any, ...], key: tuple[int, ...]) -> float:
    total = 0.0
    for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
        if index in key:
            continue
        if _is_number(left) and _is_number(right):
            total += abs(float(left) - float(right)) / (1 + abs(float(right)))
        elif left != right:
            total += 1.0
    return total


def _align_tied_runs(
    rows: list[tuple[Any, ...]], expected: list[tuple[Any, ...]], key: tuple[int, ...]
) -> list[tuple[Any, ...]]:
    aligned = list(rows)
    start = 0
    while start < len(expected):
        end = start + 1
        while end < len(expected) and all(expected[end][i] == expected[start][i] for i in key):
            end += 1
        if end - start > 1 and all(rows[p][i] == expected[start][i] for p in range(start, end) for i in key):
            pool = list(range(start, end))
            for target in range(start, end):
                best = min(pool, key=lambda p: _tie_distance(rows[p], expected[target], key))
                pool.remove(best)
                aligned[target] = rows[best]
        start = end
    return aligned


def classified_rows(
    rows: list[tuple[Any, ...]],
    expected: list[tuple[Any, ...]],
    answer: dict[str, Any],
    sql_types: list[str],
    entry: KnownDifference,
    classes: tuple[str, ...],
) -> list[tuple[Any, ...]]:
    if len(rows) != len(answer["rows"]):
        return rows
    if TIED_ORDER in classes:
        rows = _align_tied_runs(rows, expected, entry.tie_key)
    null_tokens = answer["null_tokens"]
    result = []
    for row, printed in zip(rows, answer["rows"], strict=True):
        cells = []
        for index, (value, text, kind) in enumerate(zip(row, printed, sql_types, strict=True)):
            replaced = value
            allowed = _rounding_allowed(entry, index, value, kind)
            if DISPLAY_PRECISION in classes and allowed:
                replaced = _display_cell(replaced, text, kind, null_tokens)
            if replaced is value and allowed and index in entry.columns:
                if HALF_BOUNDARY_ROUNDING in classes:
                    replaced = _half_boundary_cell(replaced, text, kind, null_tokens)
                if FLOAT_DETAIL in classes and replaced is value:
                    replaced = _float_detail_cell(replaced, text, kind, null_tokens)
                if CHAR_PADDING in classes and replaced is value:
                    replaced = _char_padding_cell(replaced, text)
            if replaced is value and HALF_BOUNDARY_ROUNDING in classes and entry.ratio and index == entry.ratio[0]:
                replaced = _half_up_ratio_cell(row, text, entry.ratio)
            cells.append(replaced)
        result.append(tuple(cells))
    return result


def side_classification(
    entry: KnownDifference | None,
    item: dict[str, Any],
    side: str,
    rows: list[tuple[Any, ...]],
    expected: list[tuple[Any, ...]],
    answer: dict[str, Any],
    query: str,
    sql: str,
    columns: list[tuple[str, str]],
    dialect: str = "duckdb",
) -> dict[str, str] | None:
    if entry is None or item[f"{side}_to_printed"]["status"] == "match":
        return None
    if entry.result_digest is not None and answer["null_order"] != "first" and rows_digest(rows) == entry.result_digest:
        return {"class": RETURNS_DIFFERENCE}
    if item[f"{side}_to_printed_display"]["status"] == "match" and DISPLAY_PRECISION in entry.classes:
        return {"class": DISPLAY_PRECISION}
    for count in range(1, len(entry.classes) + 1):
        classes = entry.classes[:count]
        if RETURNS_DIFFERENCE in classes or MALFORMED_OFFICIAL_ANSWER in classes:
            break
        transformed = classified_rows(rows, expected, answer, [kind for _, kind in columns], entry, classes)
        if compare_rows(expected, transformed, query, sql, columns, dialect)["status"] == "match":
            return {"class": classes[-1]}
    if answer["file"] in entry.variant_files and answer["null_order"] == "first":
        return {"class": NULL_ORDER_VARIANT}
    return None


def compare_rows(
    expected: list[tuple[Any, ...]],
    actual: list[tuple[Any, ...]],
    query: str,
    sql: str,
    columns: list[tuple[str, str]] | None = None,
    dialect: str = "duckdb",
) -> dict[str, Any]:
    from benchbox.core.equivalence.cross_surface import (
        _derived_order_plan,
        _order_by_result_key,
        _plan_order_violation,
    )
    from benchbox.core.equivalence.dataframe_surface import _normalize_value
    from benchbox.core.tpchavoc.validation import ResultValidator, ValidationError

    platform_columns = None
    if dialect != "duckdb":
        from benchbox.core.tpcds.schema.registry import TABLES

        platform_columns = frozenset(column.name.lower() for table in TABLES for column in table.columns)
    order_by = _order_by_result_key(sql, platform_columns=platform_columns, platform_dialect=dialect)
    try:
        ResultValidator(strip_strings=True).validate_results_exact(
            [tuple(_normalize_value(value) for value in row) for row in expected],
            [tuple(_normalize_value(value) for value in row) for row in actual],
            statement_number(query),
            0,
            order_aware=bool(order_by),
            order_by=order_by,
        )
        if order_by is None and columns and len(actual) > 1:
            plan = _derived_order_plan(sql, lambda: columns, platform_columns, dialect)
            if plan.terms or plan.status.computed:
                try:
                    violation = _plan_order_violation(plan, actual)
                except ImportError as exc:
                    raise RuntimeError("Computed ORDER BY qualification needs the benchbox[duckdb] extra") from exc
                if violation is not None:
                    raise ValidationError(f"Q{query}: {violation}")
        return {"status": "match", "rows": len(actual), "order_by": order_by}
    except ValidationError as exc:
        return {
            "status": "mismatch",
            "rows": len(actual),
            "expected_rows": len(expected),
            "detail": str(exc),
            "order_by": order_by,
        }


def statement_number(query: str) -> int:
    return int(re.sub(r"\D", "", query))


def generator_identity(backend: str, dsqgen: Any) -> dict[str, Any]:
    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME

    binaries = {"dsqgen": {"path": str(dsqgen.dsqgen_path), "sha256": sha256(dsqgen.dsqgen_path)}}
    if backend == "native":
        from benchbox.utils.native_datagen import load_benchbox_datagen

        return {
            "backend": NATIVE_BACKEND_NAME,
            "version": str(load_benchbox_datagen().__version__),
            "binaries": binaries,
        }
    from benchbox.tpcds import TPCDS

    dsdgen = TPCDS(scale_factor=1.0).generator.dsdgen_exe
    if dsdgen is None:
        raise ValueError("Missing dsdgen binary")
    return {
        "backend": "legacy",
        "version": None,
        "binaries": {**binaries, "dsdgen": {"path": str(dsdgen), "sha256": sha256(dsdgen)}},
    }


def receipt_generator(identity: dict[str, Any]) -> dict[str, Any]:
    if identity["backend"] == "legacy":
        return {"backend": "legacy", **{name: binary["sha256"] for name, binary in identity["binaries"].items()}}
    return {"backend": identity["backend"], "version": identity["version"]}


def render_statements(values: dict[str, Any], dialect: str, backend: str) -> tuple[dict[str, str], dict[str, str]]:
    from benchbox.core.equivalence.cross_surface import output_projection_names
    from benchbox.core.tpcds.dataframe_queries.parameter_adapters import dsqgen_for_backend
    from benchbox.core.tpcds.queries import exact_arithmetic_rewrites
    from benchbox.tpcds import TPCDS
    from benchbox.utils.dialect_utils import resolve_sql_dialect

    dsqgen = dsqgen_for_backend(backend)
    implementation = TPCDS(scale_factor=1.0)._impl
    resolved = resolve_sql_dialect(dialect)
    sqls: dict[str, str] = {}
    specification_sqls: dict[str, str] = {}
    for query in STATEMENTS:
        number = statement_number(query)
        raw = dsqgen.generate_with_parameters(query, values[str(number)], scale_factor=1.0, seed=1)
        specification = implementation.translate_query_text(raw, "netezza", dialect)
        translated = specification
        if exact_arithmetic_rewrites(dialect.lower(), resolved, number):
            translated = implementation.translate_query_text(raw, "netezza", dialect, query_id=number)
        executed = implementation._apply_target_dialect_overrides(
            number, translated, dialect, variant="b" if query.endswith("b") else None
        )
        before = output_projection_names(specification, dialect)
        after = output_projection_names(executed, dialect)
        if before is None or after is None:
            raise ValueError(f"Qualification cannot parse the output columns of statement {query}")
        if before != after:
            raise ValueError(f"Qualification dialect override changed the output columns of statement {query}")
        sqls[query] = executed
        specification_sqls[query] = specification
    return sqls, specification_sqls


def prepare_inputs(answers_dir: Path, dialect: str, backend: str | None = None) -> dict[str, Any]:
    from benchbox.core.tpcds.dataframe_queries import TPCDS_DATAFRAME_QUERIES
    from benchbox.core.tpcds.dataframe_queries.parameter_adapters import ADAPTERS, dsqgen_for_backend
    from benchbox.utils.datagen_backend import resolve_effective_backend

    inputs = json.loads(_INPUTS.read_text(encoding="utf-8"))
    if set(inputs["templates"]) != {f"query{number}.tpl" for number in range(1, 100)}:
        raise ValueError("Qualification template inventory must contain exactly queries 1 through 99")
    document = qualification_parameters(manifest=inputs)
    answers = official_inventory(answers_dir, inputs)
    if set(ADAPTERS) != set(range(1, 100)):
        raise ValueError("Qualification adapters must cover all 99 queries")
    backend = resolve_effective_backend(backend, "tpcds")
    dsqgen = dsqgen_for_backend(backend)
    generator = generator_identity(backend, dsqgen)
    for name, digest in inputs["templates"].items():
        if sha256(dsqgen.templates_dir / name) != digest:
            raise ValueError(f"Qualification template hash differs: {name}")
    for query in STATEMENTS:
        number = statement_number(query)
        registry_id = f"Q{number}" + ("b" if query.endswith("b") else "")
        definition = TPCDS_DATAFRAME_QUERIES.get_or_raise(registry_id)
        if definition.expression_impl is None or definition.pandas_impl is None:
            raise ValueError(f"Missing qualification implementation: {registry_id}")
        ADAPTERS[number](document["values"][str(number)])
    sqls, order_sqls = render_statements(document["values"], dialect, backend)
    if len(sqls) != 103:
        raise ValueError("Qualification SQL inventory must contain all 103 statements")
    return {
        "specification": inputs["specification"],
        "specification_audit": inputs["specification_audit"],
        "specification_url": inputs["specification_url"],
        "parameters": document,
        "parameters_sha256": sha256(_PARAMETERS),
        "parameter_values_hash": parameter_hash(document["values"]),
        "sql": sqls,
        "order_sql": order_sqls,
        "answers": answers,
        "generator": generator,
        "templates": inputs["templates"],
        "answer_manifest_sha256": sha256(_INPUTS),
    }


def _comparison_type(declared: str, values: list[tuple[Any, ...]], index: int, dialect: str) -> str:
    return translate_sql_type(declared, "duckdb", dialect) or infer_result_type(
        row[index] for row in values if index < len(row)
    )


def evaluate_statement(
    query: str,
    sql: str,
    columns: list[tuple[str, str]],
    reference: list[tuple[Any, ...]],
    answers: list[dict[str, Any]],
    candidate: list[tuple[Any, ...]] | None = None,
    *,
    dialect: str = "duckdb",
    order_sql: str | None = None,
) -> dict[str, Any]:
    if dialect != "duckdb":
        sql = translate_sql_query(sql, "duckdb", source_dialect=dialect, identify=False, strict=True)
        if order_sql is not None:
            order_sql = translate_sql_query(order_sql, "duckdb", source_dialect=dialect, identify=False, strict=True)
        columns = [
            (name, _comparison_type(kind, reference, index, dialect)) for index, (name, kind) in enumerate(columns)
        ]
    order_sql = sql if order_sql is None else order_sql
    types = [kind for _, kind in columns]
    sides = ("sql", "dataframe") if candidate is not None else ("sql",)
    parity = compare_rows(reference, candidate, query, order_sql, columns, dialect) if candidate is not None else None
    comparisons = []
    answer_error = False
    entry = KNOWN.get(query)
    for answer in answers:
        try:
            expected = convert_rows(answer, types)
        except (ValueError, ArithmeticError) as exc:
            answer_error = True
            comparisons.append(
                {
                    "file": answer["file"],
                    "sha256": answer["sha256"],
                    "null_order": answer["null_order"],
                    "status": "error",
                    "detail": str(exc),
                    "official_columns": len(answer["columns"]),
                    "sql_columns": len(types),
                }
            )
            continue
        item = {"file": answer["file"], "sha256": answer["sha256"], "null_order": answer["null_order"]}
        rows_by_side = {"sql": reference, "dataframe": candidate}
        for side in sides:
            item[f"{side}_to_printed"] = compare_rows(expected, rows_by_side[side], query, order_sql, columns, dialect)
        for side in sides:
            if item[f"{side}_to_printed"]["status"] != "match":
                rows = rows_by_side[side]
                item[f"{side}_to_printed_display"] = compare_rows(
                    expected, display_rounded(rows, answer, types, entry), query, order_sql, columns, dialect
                )
                label = side_classification(
                    entry, item, side, rows, expected, answer, query, order_sql, columns, dialect
                )
                if label is not None:
                    item[f"{side}_classification"] = label
        comparisons.append(item)
    matched = (
        not answer_error
        and (parity is None or parity["status"] == "match")
        and any(all(item[f"{side}_to_printed"]["status"] == "match" for side in sides) for item in comparisons)
    )
    status = "error" if answer_error else "match" if matched else "mismatch"
    return {
        "sql_types": types,
        "parity": parity,
        "comparisons": comparisons,
        "status": status,
        "nonempty": any(value is not None for row in reference for value in row),
        "classification": printed_classification(query, status, comparisons, sides),
    }


COMPARISON_DETAIL_LIMIT = 2000
_COMPARISON_KEYS = (
    "sql_to_printed",
    "sql_to_printed_display",
    "dataframe_to_printed",
    "dataframe_to_printed_display",
)


def comparison_detail(evaluation: dict[str, Any]) -> str | None:
    lines: list[str] = []
    for item in evaluation["comparisons"]:
        results = [item] if item.get("status") == "error" else [item[key] for key in _COMPARISON_KEYS if key in item]
        lines.extend(f"{item['file']}: {result['detail']}" for result in results if result.get("detail"))
    parity = evaluation["parity"]
    if parity is not None and parity.get("detail"):
        lines.append(f"dataframe_to_sql: {parity['detail']}")
    return "; ".join(dict.fromkeys(lines))[:COMPARISON_DETAIL_LIMIT] or None


def _expected_rows(evaluation: dict[str, Any], answers: list[dict[str, Any]]) -> int | None:
    by_file = {answer["file"]: len(answer["rows"]) for answer in answers}
    items = evaluation["comparisons"]
    chosen = next((item for item in items if item.get("sql_to_printed", {}).get("status") == "match"), None)
    chosen = chosen or next((item for item in items if "sql_to_printed" in item), None) or items[0]
    return by_file[chosen["file"]]


def qualify_tpcds(
    execute: Executor,
    answers_dir: Path,
    dialect: str,
    database: dict[str, Any],
    identity: dict[str, Any],
    backend: str | None = None,
    prepare: Prepare | None = submit_unchanged,
) -> QualificationReceipt:
    started_at = utc_now()
    inputs = prepare_inputs(answers_dir, dialect, backend)
    results = []
    for query in STATEMENTS:
        sql = inputs["sql"][query]
        sql_hash = sha256_text(sql)
        submitted_hash = None
        started = mono_time()
        try:
            answers = inputs["answers"][query]
            if query == "17":
                answers = [_unwrap_q17_answer(answer) for answer in answers]
            submitted, submitted_hash = prepared_submission(sql, prepare)
            started = mono_time()
            columns, reference = execute(submitted)
            evaluation = evaluate_statement(
                query, sql, columns, reference, answers, dialect=dialect, order_sql=inputs["order_sql"][query]
            )
        except Exception as exc:
            results.append(
                StatementResult(
                    query,
                    sql_hash,
                    None,
                    None,
                    "error",
                    elapsed_seconds(started),
                    str(exc),
                    submitted_sql_sha256=submitted_hash,
                )
            )
            continue
        failures = printed_verdict(query, evaluation["status"], evaluation["classification"], evaluation["nonempty"])
        results.append(
            StatementResult(
                query,
                sql_hash,
                len(reference),
                _expected_rows(evaluation, answers),
                statement_verdict(evaluation["status"], evaluation["classification"], failures),
                elapsed_seconds(started),
                "; ".join(failures) or None,
                comparison_detail(evaluation) if failures else None,
                submitted_hash,
            )
        )
    audit = inputs["specification_audit"]
    return QualificationReceipt(
        benchmark="tpcds",
        specification={
            "name": inputs["specification"],
            "url": inputs["specification_url"],
            "pdf_sha256": audit["pdf_sha256"],
        },
        parameters={
            "values_file_sha256": inputs["parameters_sha256"],
            "canonical_values_sha256": inputs["parameter_values_hash"],
        },
        answers={
            "manifest_sha256": inputs["answer_manifest_sha256"],
            "files": {answer["file"]: answer["sha256"] for files in inputs["answers"].values() for answer in files},
        },
        templates=inputs["templates"],
        generator=receipt_generator(inputs["generator"]),
        database=database,
        identity={"dialect": dialect, **identity},
        expected_statements=STATEMENTS,
        statements=tuple(results),
        started_at=started_at,
        ended_at=utc_now(),
    )
