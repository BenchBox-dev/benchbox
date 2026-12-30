from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.results.corpus_rule import (
    HELD_RETIRED_MARKET_HISTORY,
    HELD_RETIRED_TABLE_PUBLICATION,
    HELD_RETIRED_XML_READER,
    LANE_OWN,
    RETIRED_HELD_REASONS,
    derive_outcome,
    facts_from_result,
)
from benchbox.core.results.result_outcome import facts_from_json, facts_to_json
from benchbox.core.tpcdi.platform_profile import profile_for

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BUNDLES = Path(__file__).resolve().parents[4] / "results-data" / "bundles"
SWAPPING_PLATFORMS = ("starrocks", "doris")
SIDECARS = (".manifest.json", ".plans.json", ".tuning.json", ".override.json")


def _published(platform: str) -> dict:
    bundle = next(
        path for path in sorted((BUNDLES / "tpcdi" / platform).rglob("*.json")) if not path.name.endswith(SIDECARS)
    )
    return json.loads(bundle.read_text(encoding="utf-8"))


def _outcome(payload: dict):
    return derive_outcome(facts_from_json(facts_to_json(facts_from_result(payload))))


@pytest.mark.parametrize("platform", SWAPPING_PLATFORMS)
def test_a_result_published_by_swapping_tables_is_not_ranked_and_says_why(platform: str) -> None:
    payload = _published(platform)

    outcome = _outcome(payload)

    assert (outcome.lanes, outcome.held_reason, outcome.ranked) == ((), HELD_RETIRED_TABLE_PUBLICATION, False)
    assert (outcome.public_admission, outcome.maintainer_admission) == (True, True)
    assert "hid them from other sessions" in outcome.labels[-1]


@pytest.mark.parametrize("platform", SWAPPING_PLATFORMS)
def test_a_result_published_by_the_current_profile_is_ranked(platform: str) -> None:
    payload = _published(platform)
    payload["benchmark"]["tpcdi"]["etl"]["strategies"] = dict(profile_for(platform).strategies)

    outcome = _outcome(payload)

    assert (outcome.lanes, outcome.held_reason) == ((LANE_OWN,), None)


def test_earlier_market_history_runs_remain_admitted_but_do_not_set_the_current_score() -> None:
    bundle = next((BUNDLES / "tpcdi" / "clickhouse-local" / "sf3").glob("*_5484ad8d.json"))
    payload = json.loads(bundle.read_text(encoding="utf-8"))
    outcome = _outcome(payload)

    assert outcome.public_admission and outcome.maintainer_admission
    assert (outcome.lanes, outcome.score_source, outcome.held_reason) == ((), None, HELD_RETIRED_MARKET_HISTORY)
    assert "market history" in outcome.labels[-1]

    payload["run"]["timestamp"] = "2026-12-26T00:00:00.000000"
    assert _outcome(payload).ranked


def _expected_hold(payload: dict) -> str | None:
    etl = ((payload.get("benchmark") or {}).get("tpcdi") or {}).get("etl") or {}
    strategies = etl.get("strategies") or {}
    if strategies.get("xml") == "webbed":
        return HELD_RETIRED_XML_READER
    if etl.get("platform") in SWAPPING_PLATFORMS and strategies.get("apply") == "shadow_swap":
        return HELD_RETIRED_TABLE_PUBLICATION
    if etl.get("platform") == "clickhouse-local" and payload["run"]["id"] in ("5484ad8d", "08a780dd", "5e494e70"):
        return HELD_RETIRED_MARKET_HISTORY
    return None


def test_only_the_retired_strategies_are_held_across_the_published_corpus() -> None:
    held, expected = {}, {}
    for path in sorted(BUNDLES.rglob("*.json")):
        if path.name.endswith(SIDECARS):
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        reason = facts_from_result(payload).retired_strategy
        if reason is not None:
            held[path.name] = reason
        if _expected_hold(payload) is not None:
            expected[path.name] = _expected_hold(payload)

    assert held == expected
    assert set(held.values()) == RETIRED_HELD_REASONS
