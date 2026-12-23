from __future__ import annotations

import hashlib
import importlib
from dataclasses import dataclass
from pathlib import Path

import yaml

from benchbox.core.tpcdi.etl.staging import ETL_DIR

MAPPING_PATH = Path(__file__).with_name("SQL_MAPPING.yaml")


@dataclass(frozen=True)
class SqlMapping:
    sql: str
    function: str
    sha256: str


def load_mapping(path: Path = MAPPING_PATH) -> dict[str, SqlMapping]:
    entries = yaml.safe_load(path.read_text(encoding="utf-8"))["mappings"]
    return {sql: SqlMapping(sql, entry["function"], entry["sha256"]) for sql, entry in entries.items()}


def _resolves(function: str) -> bool:
    module_name, _, name = function.rpartition(".")
    try:
        return callable(getattr(importlib.import_module(module_name), name, None))
    except ImportError:
        return False


def mapping_problems(etl_dir: Path = ETL_DIR, mapping: dict[str, SqlMapping] | None = None) -> list[str]:
    mapping = load_mapping() if mapping is None else mapping
    files = {path.relative_to(etl_dir).as_posix(): path for path in etl_dir.rglob("*.sql")}
    problems = [f"{sql} has no DataFrame function in the mapping" for sql in sorted(files.keys() - mapping.keys())]
    problems += [f"{sql} is mapped but is not an ETL SQL file" for sql in sorted(mapping.keys() - files.keys())]
    for sql in sorted(files.keys() & mapping.keys()):
        entry = mapping[sql]
        if hashlib.sha256(files[sql].read_bytes()).hexdigest() != entry.sha256:
            problems.append(f"{sql} changed since {entry.function} was written to mirror it")
        if not _resolves(entry.function):
            problems.append(f"{sql} names {entry.function}, which does not exist")
    return problems
