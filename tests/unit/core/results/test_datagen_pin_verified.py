from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from benchbox.core.results.corpus_rule import TPCDI_VERIFIED_NATIVE_VERSIONS, VERIFIED_QUERY_GENERATOR_VERSIONS
from benchbox.utils.datagen_version import VERIFIED_BYTE_IDENTICAL_BACKENDS

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PYPROJECT = Path(__file__).resolve().parents[4] / "pyproject.toml"


def pinned_datagen_version() -> str:
    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    pins = {m.group(1) for d in dependencies if (m := re.match(r"benchbox-datagen==([^;\s]+)", d))}
    assert len(pins) == 1
    return pins.pop()


def test_pinned_datagen_version_is_verified_for_tpcdi_results() -> None:
    assert pinned_datagen_version() in TPCDI_VERIFIED_NATIVE_VERSIONS


def test_pinned_datagen_version_is_verified_for_query_generation() -> None:
    version = pinned_datagen_version()
    assert version in VERIFIED_QUERY_GENERATOR_VERSIONS
    assert {benchmark for benchmark, verified in VERIFIED_BYTE_IDENTICAL_BACKENDS if verified == version} >= {
        "tpch",
        "tpcds",
    }
