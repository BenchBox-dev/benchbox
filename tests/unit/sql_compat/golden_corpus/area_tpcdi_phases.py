from __future__ import annotations

from . import Case, frozen_legacy
from ._tpcdi_platform import PHASE_STATEMENTS, render_phase_statement

AREA = "area_tpcdi_phases"

TPCDI_PHASE_TARGETS = ("duckdb",)


def case_id(target: str, name: str) -> str:
    return f"tpcdi-phases:{target}:{name}"


def cases() -> list[Case]:
    return [
        Case(case_id(target, name), frozen_legacy(AREA, case_id(target, name)), render_phase_statement(sql, target))
        for name, sql in PHASE_STATEMENTS.items()
        for target in TPCDI_PHASE_TARGETS
    ]
