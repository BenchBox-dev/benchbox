from __future__ import annotations

import pytest

from tests.unit.sql_compat.golden_corpus import (
    METADATA,
    area_cases,
    area_names,
    differences,
    recorded,
)
from tests.unit.sql_compat.test_fork_golden_corpus import ENGINE_RENDERED_AREAS

pytestmark = [pytest.mark.unit, pytest.mark.medium]

AREAS = area_names()


@pytest.mark.parametrize("area", ENGINE_RENDERED_AREAS)
def test_recorded_differences_name_existing_cases_for_engine_rendered_areas(area: str):
    assert area in AREAS
    assert set(recorded(area)) <= {case.id for case in area_cases(area)}


@pytest.mark.parametrize("area", AREAS)
def test_legacy_and_fork_differences_equal_the_recorded_set(area: str):
    stored = {
        case_id: {k: v for k, v in entry.items() if k not in METADATA} for case_id, entry in recorded(area).items()
    }
    assert differences(area) == stored, (
        f"{area}: legacy and fork output differ from the owner-accepted set. "
        "Review the change, then run `uv run -- python -m tests.unit.sql_compat.golden_corpus "
        f"{area}` to record it."
    )


@pytest.mark.parametrize("area", AREAS)
def test_area_has_cases(area: str):
    assert area_cases(area)
