from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path


def refuse_repeated_sources(tables: Mapping[str, Iterable[str | Path]]) -> None:
    for table, paths in tables.items():
        seen: set[str] = set()
        for path in paths:
            absolute = os.path.abspath(path)
            if absolute in seen:
                raise ValueError(
                    f"Table '{table}' lists the source file {path} more than once, so its rows would load twice. "
                    "Remove the repeated entry."
                )
            seen.add(absolute)


__all__ = ["refuse_repeated_sources"]
