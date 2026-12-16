from __future__ import annotations

from . import Case, frozen_legacy
from ._tpcdi_platform import STEPS, render_etl_step

AREA = "area_tpcdi_etl"

TPCDI_ETL_TARGETS = ("duckdb",)


def case_id(target: str, name: str) -> str:
    return f"tpcdi-etl:{target}:{name}"


def cases() -> list[Case]:
    return [
        Case(case_id(target, name), frozen_legacy(AREA, case_id(target, name)), render_etl_step(step, target))
        for name, step in STEPS
        for target in TPCDI_ETL_TARGETS
    ]
