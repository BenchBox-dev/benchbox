from __future__ import annotations

from collections.abc import Callable
from functools import cache

from benchbox.core.tpcdi.appendix import load_appendix_sql

from . import Case, _frozen, frozen_legacy
from ._tpcdi_platform import (
    APPENDIX_NAMES,
    PHASE_STATEMENTS,
    STEPS,
    appendix_chunks,
    render_etl_step,
    render_phase_statement,
)

AREA = "area_tpcdi_clickhouse_local"
APPENDIX_AREA = "area_tpcdi_appendix"
PLATFORM = "clickhouse-local"
LEGACY_APPENDIX_TARGET = "clickhouse"
PIECE_LENGTH = 4000


def pieces(sql: str) -> tuple[str, ...]:
    return tuple(
        chunk[start : start + PIECE_LENGTH]
        for chunk in appendix_chunks(sql, PLATFORM)
        for start in range(0, max(len(chunk), 1), PIECE_LENGTH)
    )


def etl_id(name: str) -> str:
    return f"tpcdi-etl:{PLATFORM}:{name}"


def phase_id(name: str) -> str:
    return f"tpcdi-phases:{PLATFORM}:{name}"


def chunk_id(name: str, position: int | str) -> str:
    return f"tpcdi-appendix:{PLATFORM}:{name}:{position}"


@cache
def legacy_chunks(name: str) -> tuple[str, ...]:
    return pieces(_frozen(APPENDIX_AREA)[f"tpcdi-appendix:{LEGACY_APPENDIX_TARGET}:{name}"])


@cache
def rendered_chunks(name: str) -> tuple[str, ...]:
    return pieces(load_appendix_sql(name, PLATFORM).sql)


def legacy_chunk(name: str, position: int) -> Callable[[], str]:
    return lambda: legacy_chunks(name)[position]


def rendered_chunk(name: str, position: int) -> Callable[[], str]:
    return lambda: rendered_chunks(name)[position]


def appendix_cases(name: str) -> list[Case]:
    cases = [
        Case(
            chunk_id(name, "count"),
            lambda: str(len(legacy_chunks(name))),
            lambda: str(len(rendered_chunks(name))),
        )
    ]
    cases.extend(
        Case(chunk_id(name, position), legacy_chunk(name, position), rendered_chunk(name, position))
        for position in range(len(legacy_chunks(name)))
    )
    return cases


def cases() -> list[Case]:
    found = [
        Case(etl_id(name), frozen_legacy(AREA, etl_id(name)), render_etl_step(step, PLATFORM)) for name, step in STEPS
    ]
    found.extend(
        Case(phase_id(name), frozen_legacy(AREA, phase_id(name)), render_phase_statement(sql, PLATFORM))
        for name, sql in PHASE_STATEMENTS.items()
    )
    for name in APPENDIX_NAMES:
        found.extend(appendix_cases(name))
    return found
