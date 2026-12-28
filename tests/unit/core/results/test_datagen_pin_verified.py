from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from benchbox.utils.datagen_frozen_history import (
    _BASE_ERA_NATIVE_VERSIONS,
    TPCDI_VERIFIED_NATIVE_VERSIONS,
    VERIFIED_BYTE_IDENTICAL_BACKENDS,
    VERIFIED_NATIVE_VECTOR_VERSIONS,
    VERIFIED_OBT_OUTPUT_SCALES,
    VERIFIED_QUERY_GENERATOR_VERSIONS,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PYPROJECT = Path(__file__).resolve().parents[4] / "pyproject.toml"


def _datagen_requirement() -> Requirement:
    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    (requirement,) = [Requirement(item) for item in dependencies if item.startswith("benchbox-datagen")]
    return requirement


def test_the_installed_library_satisfies_the_range_pin() -> None:
    requirement = _datagen_requirement()

    assert requirement.specifier.contains(importlib.metadata.version("benchbox-datagen"), prereleases=False)


def test_the_pin_is_a_range_not_an_exact_version() -> None:
    operators = {specifier.operator for specifier in _datagen_requirement().specifier}

    assert "==" not in operators
    assert {">=", "<"} <= operators


def test_frozen_history_stops_before_the_contract_floor() -> None:
    floor = min(spec.version for spec in _datagen_requirement().specifier if spec.operator == ">=")
    versions = {
        *VERIFIED_QUERY_GENERATOR_VERSIONS,
        *TPCDI_VERIFIED_NATIVE_VERSIONS,
        *VERIFIED_NATIVE_VECTOR_VERSIONS,
        *_BASE_ERA_NATIVE_VERSIONS,
        *VERIFIED_OBT_OUTPUT_SCALES,
        *(version for _, version in VERIFIED_BYTE_IDENTICAL_BACKENDS),
    }

    assert all(tuple(map(int, version.split("."))) < tuple(map(int, floor.split("."))) for version in versions)
