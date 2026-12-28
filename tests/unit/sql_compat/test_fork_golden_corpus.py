from __future__ import annotations

import pytest

from tests.unit.sql_compat.golden_corpus import (
    CLASSES,
    area_cases,
    area_names,
    classified,
    classify,
    recorded,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

AREAS = area_names()
ENGINE_RENDERED_AREAS = ("area_tpcdi_clickhouse_local",)


def test_every_moved_area_has_a_corpus():
    assert AREAS


@pytest.mark.parametrize("area", [name for name in AREAS if name not in ENGINE_RENDERED_AREAS])
def test_recorded_differences_name_existing_cases(area: str):
    assert set(recorded(area)) <= {case.id for case in area_cases(area)}


@pytest.mark.parametrize("area", [name for name in AREAS if classified(name)])
def test_every_recorded_difference_is_classified_and_none_is_a_fork_gap(area: str):
    entries = recorded(area)
    unclassified = sorted(case_id for case_id, entry in entries.items() if entry.get("classification") not in CLASSES)
    assert not unclassified, f"{area}: unclassified differences {unclassified[:5]}"
    gaps = sorted(case_id for case_id, entry in entries.items() if entry["classification"] == "fork-gap")
    assert not gaps, f"{area}: fork gaps awaiting a fork fix {gaps[:5]}"
    assert all(entry.get("reason") for entry in entries.values())
    stale = sorted(
        case_id
        for case_id, entry in entries.items()
        if classify(area, case_id, entry) != {"classification": entry["classification"], "reason": entry["reason"]}
    )
    assert not stale, f"{area}: classification no longer verified by its rule {stale[:5]}"
