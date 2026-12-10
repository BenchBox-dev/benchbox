from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchbox.core.results.plans_companion import plans_companion_text


def canonical_json_text(payload: Any) -> str:

    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def canonical_json_bytes(payload: Any) -> bytes:

    return canonical_json_text(payload).encode("utf-8")


def canonical_companion_text(name: str, payload: Any) -> str:
    if name.endswith(".plans.json") and isinstance(payload, dict):
        return plans_companion_text(payload, drop_platform_metadata=True)
    return canonical_json_text(payload)


def canonical_companion_bytes(name: str, payload: Any) -> bytes:
    return canonical_companion_text(name, payload).encode("utf-8")


def canonical_json_file_bytes(path: Path) -> bytes:

    return canonical_companion_bytes(path.name, json.loads(path.read_text(encoding="utf-8")))


__all__ = [
    "canonical_companion_bytes",
    "canonical_companion_text",
    "canonical_json_bytes",
    "canonical_json_file_bytes",
    "canonical_json_text",
]
