from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from benchbox.core.tpcdi.audit_modifications import modification_rewrites
from benchbox.core.tpcdi.platform_profile import TPCDIPlatformProfile, profile_for
from benchbox.utils.dialect_utils import resolve_sql_dialect, split_sql_statements, translate_sql_query

APPENDIX_DIR = Path(__file__).resolve().parents[2] / "_binaries" / "tpc-di"

APPENDIX_FILES = {
    "audit": "tpcdi_audit.sql",
    "validation": "tpcdi_validation.sql",
    "visibility_1": "tpcdi_visibility_1.sql",
    "visibility_2": "tpcdi_visibility_2.sql",
}

SOURCE_DIALECT = "postgres"

VISIBILITY_FILES = ("visibility_1", "visibility_2")

RECEIPT_SUPPORT_FILES = ("validation", *VISIBILITY_FILES)

DUMMY_TABLE_PLACEHOLDER = "FROM DUMMY TABLE"

_DUMMY_TABLE_PATTERN = re.compile(r"\bfrom\s+dummy\s+table\b", re.IGNORECASE)


@dataclass(frozen=True)
class PreStep:
    token: str
    replacement: str
    occurrences: int


@dataclass(frozen=True)
class AppendixSql:
    name: str
    platform: str
    source_dialect: str
    target_dialect: str
    sql: str
    pre_steps: tuple[PreStep, ...]
    stored_sha256: str
    modifications: tuple[str, ...] = ()

    def statements(self) -> list[str]:
        return split_sql_statements(self.sql, self.target_dialect)


def appendix_path(name: str) -> Path:
    if name not in APPENDIX_FILES:
        raise ValueError(f"Unknown appendix SQL: {name}")
    path = APPENDIX_DIR / APPENDIX_FILES[name]
    if not path.is_file():
        raise FileNotFoundError(
            f"TPC-DI appendix SQL {APPENDIX_FILES[name]} is missing from this installation (expected at {path})"
        )
    return path


def stored_sha256(name: str) -> str:
    return hashlib.sha256(appendix_path(name).read_bytes()).hexdigest()


def load_appendix_sql(
    name: str, platform: str = "duckdb", *, profile: TPCDIPlatformProfile | None = None
) -> AppendixSql:
    path = appendix_path(name)
    profile = profile or profile_for(platform)
    target = resolve_sql_dialect(profile.dialect if profile else platform)
    modifications = profile.appendix_modifications if profile else ()
    if profile and name in RECEIPT_SUPPORT_FILES:
        modifications = (*modifications, *profile.reporting_modifications)
    if profile and name in VISIBILITY_FILES:
        modifications = (*modifications, *profile.visibility_modifications)
    raw = path.read_bytes()

    text, count = _DUMMY_TABLE_PATTERN.subn("", raw.decode("utf-8"))
    pre_steps = (PreStep(DUMMY_TABLE_PLACEHOLDER, "", count),) if count else ()

    rewrites = modification_rewrites(modifications)
    if profile and name == "validation":
        rewrites = [*profile.validation_rewrites, *rewrites]
    sql = translate_sql_query(
        text,
        target,
        source_dialect=SOURCE_DIALECT,
        identify=False,
        strict="raise_unsupported",
        rewrites=rewrites or None,
    )

    return AppendixSql(
        name=name,
        platform=profile.platform if profile else platform.lower(),
        source_dialect=SOURCE_DIALECT,
        target_dialect=target,
        sql=sql,
        pre_steps=pre_steps,
        stored_sha256=hashlib.sha256(raw).hexdigest(),
        modifications=tuple(modifications),
    )


def load_all_appendix_sql(platform: str = "duckdb") -> dict[str, AppendixSql]:
    return {name: load_appendix_sql(name, platform) for name in APPENDIX_FILES}


def receipt_sha256(audit_statements: Iterable[str], profile: TPCDIPlatformProfile) -> str:
    supporting = (
        statement
        for name in RECEIPT_SUPPORT_FILES
        for statement in load_appendix_sql(name, profile=profile).statements()
    )
    digest = hashlib.sha256()
    for statement in (*audit_statements, *supporting):
        digest.update(statement.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()
