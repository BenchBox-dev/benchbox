from __future__ import annotations

from collections.abc import Callable
from functools import cache

from . import Case, _frozen, frozen_legacy
from ._tpcdi_platform import APPENDIX_NAMES, appendix_chunks, render_appendix, rendered_appendix_chunks

AREA = "area_tpcdi_appendix"

TPCDI_APPENDIX_TARGETS = ("duckdb", "postgresql", "snowflake", "clickhouse", "datafusion", "trino")
CHUNKED_TARGETS = ("datafusion", "postgresql", "trino")


def case_id(target: str, name: str) -> str:
    return f"tpcdi-appendix:{target}:{name}"


def chunk_id(target: str, name: str, position: int | str) -> str:
    return f"{case_id(target, name)}:{position}"


@cache
def frozen_chunks(target: str, name: str) -> tuple[str, ...]:
    return appendix_chunks(_frozen(AREA)[case_id(target, name)], target)


def frozen_chunk(target: str, name: str, position: int) -> Callable[[], str]:
    return lambda: frozen_chunks(target, name)[position]


def rendered_chunk(target: str, name: str, position: int) -> Callable[[], str]:
    return lambda: rendered_appendix_chunks(name, target)[position]


def chunk_count(target: str, name: str) -> tuple[Callable[[], str], Callable[[], str]]:
    return (
        lambda: str(len(frozen_chunks(target, name))),
        lambda: str(len(rendered_appendix_chunks(name, target))),
    )


def chunked_cases(target: str, name: str) -> list[Case]:
    legacy_count, fork_count = chunk_count(target, name)
    cases = [Case(chunk_id(target, name, "count"), legacy_count, fork_count)]
    cases.extend(
        Case(
            chunk_id(target, name, position),
            frozen_chunk(target, name, position),
            rendered_chunk(target, name, position),
        )
        for position in range(len(frozen_chunks(target, name)))
    )
    return cases


def cases() -> list[Case]:
    found: list[Case] = []
    for name in APPENDIX_NAMES:
        for target in TPCDI_APPENDIX_TARGETS:
            if target in CHUNKED_TARGETS:
                found.extend(chunked_cases(target, name))
            else:
                found.append(
                    Case(
                        case_id(target, name), frozen_legacy(AREA, case_id(target, name)), render_appendix(name, target)
                    )
                )
    return found
