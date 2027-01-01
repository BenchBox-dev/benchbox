from __future__ import annotations

import re
from pathlib import Path

import pytest

FAST_TIER_EXPRESSION = "fast and not (slow or stress or resource_heavy or live_integration)"
_FAST_WORD = re.compile(rb"fast", re.IGNORECASE)
_NAMED_PATHS = pytest.StashKey[frozenset[Path]]()


def _named_paths(config: pytest.Config) -> frozenset[Path]:
    if _NAMED_PATHS not in config.stash:
        base = config.invocation_params.dir
        config.stash[_NAMED_PATHS] = frozenset((base / arg.partition("::")[0]).resolve() for arg in config.args)
    return config.stash[_NAMED_PATHS]


def cannot_hold_fast_tests(path: Path, config: pytest.Config) -> bool:
    if config.option.markexpr != FAST_TIER_EXPRESSION:
        return False
    if path.suffix != ".py" or not (path.name.startswith("test_") or path.stem.endswith("_test")):
        return False
    if path.resolve() in _named_paths(config):
        return False
    return _FAST_WORD.search(path.read_bytes()) is None
