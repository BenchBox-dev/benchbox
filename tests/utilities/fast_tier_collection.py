from __future__ import annotations

import re
from pathlib import Path

import pytest

FAST_TIER_EXPRESSION = "fast and not (slow or stress or resource_heavy or live_integration)"
_FAST_WORD = re.compile(rb"fast", re.IGNORECASE)


def mentions_fast(path: Path) -> bool:
    return _FAST_WORD.search(path.read_bytes()) is not None


def cannot_hold_fast_tests(path: Path, config: pytest.Config) -> bool:
    if config.option.markexpr != FAST_TIER_EXPRESSION:
        return False
    if path.suffix != ".py" or not (path.name.startswith("test_") or path.stem.endswith("_test")):
        return False
    return not mentions_fast(path)
