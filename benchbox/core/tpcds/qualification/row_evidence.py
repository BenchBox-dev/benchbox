from __future__ import annotations

import hashlib
import json
import re
import traceback
from datetime import date, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from benchbox.core.tpcds.qualification.classification import ROW_WIDTH_ERROR

Rows = list[tuple[Any, ...]]

_SUFFIX = ".rows"
_PACKAGE = Path(str(files("benchbox")))
_KINDS = (
    ("Row count mismatch", "row_count"),
    ("Column count mismatch", "column_count"),
    ("tie-group count", "order_groups"),
    ("ORDER BY key mismatch", "order_key"),
    ("breaks the ORDER BY", "order"),
    ("cannot be verified", "order_unverifiable"),
    ("could not evaluate the sort keys", "order_unverifiable"),
    ("tie group", "tie_group"),
    ("mismatch", "value"),
)


def evidence_path(private_dir: Path, engine: str, query: str) -> Path:
    return private_dir / f"{engine}-{query}{_SUFFIX}"


def _encode_cell(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, datetime):
        return ["datetime", value.isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    raise ValueError("Unsupported qualification row type")


def _decode_cell(value: Any) -> Any:
    if not isinstance(value, list):
        return value
    kind, text = value
    return (datetime if kind == "datetime" else date).fromisoformat(text)


def write_rows(path: Path, rows: Rows) -> str:
    data = json.dumps([[_encode_cell(cell) for cell in row] for row in rows]).encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def read_rows(path: Path, digest: str) -> Rows:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Qualification row evidence differs from its digest")
    return [tuple(map(_decode_cell, row)) for row in json.loads(data)]


def discard_rows(private_dir: Path) -> None:
    for path in private_dir.glob(f"*{_SUFFIX}"):
        path.unlink()


def describe_error(exc: BaseException) -> dict[str, Any]:
    described: dict[str, Any] = {"type": type(exc).__name__}
    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        path = Path(frame.filename)
        if path.is_relative_to(_PACKAGE):
            described["at"] = f"{path.relative_to(_PACKAGE.parent).as_posix()}:{frame.lineno}"
            described["function"] = frame.name
            break
    return described


def _difference(detail: str, columns: list[tuple[str, str]]) -> dict[str, Any]:
    difference: dict[str, Any] = {"kind": next((kind for text, kind in _KINDS if text in detail), "other")}
    if row := re.search(r"\b(?:row|position) (\d+)", detail):
        difference["row"] = int(row[1])
    if column := re.search(r"\bcolumn (\d+)", detail):
        difference["column"] = int(column[1])
        if difference["column"] < len(columns):
            difference["column_name"] = columns[difference["column"]][0]
    return difference


def withhold_values(evaluation: dict[str, Any], columns: list[tuple[str, str]]) -> None:
    results = [evaluation["parity"]]
    for item in evaluation["comparisons"]:
        results.append(item)
        results.extend(value for value in item.values() if isinstance(value, dict))
    for result in results:
        if "detail" in result and result["detail"] != ROW_WIDTH_ERROR:
            result["difference"] = _difference(result.pop("detail"), columns)
