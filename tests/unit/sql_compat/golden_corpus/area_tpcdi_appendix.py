from __future__ import annotations

from . import Case, frozen_legacy
from ._tpcdi_platform import APPENDIX_NAMES, render_appendix

AREA = "area_tpcdi_appendix"

TPCDI_APPENDIX_TARGETS = ("duckdb", "postgresql", "snowflake", "clickhouse", "datafusion", "trino")


def case_id(target: str, name: str) -> str:
    return f"tpcdi-appendix:{target}:{name}"


def cases() -> list[Case]:
    return [
        Case(case_id(target, name), frozen_legacy(AREA, case_id(target, name)), render_appendix(name, target))
        for name in APPENDIX_NAMES
        for target in TPCDI_APPENDIX_TARGETS
    ]
