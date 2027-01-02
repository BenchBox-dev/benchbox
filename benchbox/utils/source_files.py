from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePath
from typing import Any


def is_plain_relative(name: str | PurePath) -> bool:
    path = Path(name)
    return not path.anchor and ".." not in path.parts


def read_json_object(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        document = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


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


__all__ = ["is_plain_relative", "read_json_object", "refuse_repeated_sources"]
