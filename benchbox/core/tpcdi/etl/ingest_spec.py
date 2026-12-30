from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from benchbox.utils.dialect_utils import parse_sql_statements, sql_expressions

SOURCE_DIALECT = "duckdb"
DEFAULT_DELIMITER = ","
DEFAULT_QUOTE = '"'
FINWIRE_PATTERN = "FINWIRE[0-9][0-9][0-9][0-9]Q[1-4]"
HISTORICAL_PART_TABLES = ("Trade", "TradeHistory", "CashTransaction", "HoldingHistory", "WatchHistory", "DailyMarket")
_TEXT_PART = re.compile(rf"({'|'.join(HISTORICAL_PART_TABLES)})_[0-9]{{2,}}\.txt")


def historical_part_table(path: Path) -> str | None:
    if path.parent.name != "Batch1":
        return None
    match = _TEXT_PART.fullmatch(path.name)
    return match[1] if match else None


READ_CSV_OPTIONS = frozenset({"delim", "header", "quote", "escape", "nullstr", "filename", "columns"})


class IngestSpecError(ValueError):
    pass


@dataclass(frozen=True)
class IngestSpec:
    parameter: str
    delimiter: str
    quote: str
    escape: str
    null_string: str | None
    header: bool
    filename: bool
    columns: tuple[tuple[str, str], ...]


def _text(node: Any, option: str) -> str:
    exp = sql_expressions()
    if isinstance(node, exp.Literal) and node.is_string:
        return str(node.this)
    if isinstance(node, exp.Chr) and len(node.expressions) == 1:
        return chr(int(node.expressions[0].this))
    raise IngestSpecError(f"read_csv option {option} is not a string or chr() literal")


def _flag(node: Any, option: str) -> bool:
    if not isinstance(node, sql_expressions().Boolean):
        raise IngestSpecError(f"read_csv option {option} is not a boolean literal")
    return bool(node.this)


def _columns(node: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(node, sql_expressions().Struct):
        raise IngestSpecError("read_csv columns is not a struct literal")
    return tuple((item.this.name, _text(item.expression, "columns")) for item in node.expressions)


@cache
def parse_ingest_spec(sql: str) -> IngestSpec | None:
    exp = sql_expressions()
    calls = list(parse_sql_statements(sql, SOURCE_DIALECT)[0].find_all(exp.ReadCSV))
    if not calls:
        return None
    if len(calls) > 1:
        raise IngestSpecError(f"expected one read_csv call, found {len(calls)}")
    call = calls[0]
    if not isinstance(call.this, exp.Placeholder):
        raise IngestSpecError("read_csv path is not a named parameter")
    options = {item.this.name.lower(): item.expression for item in call.expressions if isinstance(item, exp.EQ)}
    unknown = set(options) - READ_CSV_OPTIONS
    if unknown:
        raise IngestSpecError(f"unsupported read_csv options: {', '.join(sorted(unknown))}")
    if "columns" not in options:
        raise IngestSpecError("read_csv names no columns")
    quote = _text(options["quote"], "quote") if "quote" in options else DEFAULT_QUOTE
    return IngestSpec(
        parameter=call.this.name,
        delimiter=_text(options["delim"], "delim") if "delim" in options else DEFAULT_DELIMITER,
        quote=quote,
        escape=_text(options["escape"], "escape") if "escape" in options else quote,
        null_string=_text(options["nullstr"], "nullstr") if "nullstr" in options else None,
        header=_flag(options["header"], "header") if "header" in options else False,
        filename=_flag(options["filename"], "filename") if "filename" in options else False,
        columns=_columns(options["columns"]),
    )


def resolve_paths(value: str | Sequence[str]) -> list[str]:
    if not isinstance(value, str):
        return [str(path) for path in value]
    path = Path(value)
    if prepared := prepared_paths(path):
        return prepared
    if path.name != FINWIRE_PATTERN:
        return [value]
    return sorted(str(match) for match in path.parent.glob(FINWIRE_PATTERN))


def prepared_paths(path: Path) -> list[str]:
    historical = path.parent.name == "Batch1" and path.suffix == ".txt" and path.stem in HISTORICAL_PART_TABLES
    plain = path.is_file()
    if plain and not historical:
        return []
    stem = "FINWIRE" if path.name == FINWIRE_PATTERN else path.stem
    suffix = re.escape(path.suffix)
    name = re.compile(rf"{re.escape(stem)}(?:(?:_([0-9]{{2,}}))?(?:\.parquet|{suffix}\.zst)|_([0-9]{{2,}}){suffix})")
    matches = [
        (int(match[1] or match[2] or -1), str(member))
        for member in path.parent.glob(f"{stem}*")
        if (match := name.fullmatch(member.name)) and member.is_file()
    ]
    matches.sort()
    if len({tuple(Path(member).suffixes) for _, member in matches}) > 1:
        raise IngestSpecError(f"Source parts of {stem} mix file formats in {path.parent}")
    if historical and matches:
        if plain or (len(matches) > 1 and matches[0][0] == -1):
            raise IngestSpecError(f"Ambiguous plain and split historical sources for {path}")
        if matches[0][0] >= 0 and any(number != index for index, (number, _) in enumerate(matches)):
            raise IngestSpecError(f"Expected consecutive historical parts from 00 without duplicates for {path}")
    return [member for _, member in matches]


def historical_text_paths(path: Path) -> list[Path]:
    if path.parent.name == "Batch1" and path.suffix == ".txt" and path.stem in HISTORICAL_PART_TABLES:
        return [Path(member) for member in prepared_paths(path) if Path(member).suffix == ".txt"] or [path]
    return [path]
