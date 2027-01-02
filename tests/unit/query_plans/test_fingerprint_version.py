from __future__ import annotations

import pytest

import benchbox
from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser
from benchbox.core.query_plans.parsers.registry import get_parser_registry
from benchbox.core.results.query_plan_models import FINGERPRINT_VERSION
from tests.utilities.plan_fingerprints import (
    RAISE_VERSION,
    RECORD_COMMAND,
    changed_plans,
    current_fingerprints,
    recorded_fingerprints,
    updated_record,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_a_changed_plan_fingerprint_needs_a_new_version():
    recorded = recorded_fingerprints()
    current, parsers = current_fingerprints()
    registry = get_parser_registry()

    assert recorded["fingerprint_version"] == FINGERPRINT_VERSION, f"Run `{RECORD_COMMAND}` for the new version."
    assert recorded["released"]["benchbox_version"] == benchbox.__version__, (
        f"BenchBox {benchbox.__version__} is being released. Run `{RECORD_COMMAND}` to record its fingerprint version."
    )
    assert changed_plans(recorded["plans"], current) == [], RAISE_VERSION
    assert recorded["plans"].keys() == current.keys(), f"Recorded plans were added or edited. Run `{RECORD_COMMAND}`."
    assert parsers == {
        name for platform in registry.get_all_platforms() for _, name in registry.get_parser_versions(platform)
    }


def test_a_parser_change_is_recorded_only_under_an_unreleased_version(monkeypatch):
    recorded = recorded_fingerprints()
    parse = DuckDBQueryPlanParser.parse_explain_output

    def parse_differently(self, query_id, text):
        plan = parse(self, query_id, text)
        plan.logical_root.offset_count = 987
        plan.refresh_fingerprint()
        return plan

    monkeypatch.setattr(DuckDBQueryPlanParser, "parse_explain_output", parse_differently)
    current, _ = current_fingerprints()

    assert any(name.startswith("duckdb/") for name in changed_plans(recorded["plans"], current))
    unreleased = {
        **recorded,
        "fingerprint_version": 4,
        "released": {"benchbox_version": "1.0", "fingerprint_version": 3},
    }
    record = updated_record(unreleased, current, 4, release="1.0")
    assert changed_plans(record["plans"], current) == []
    assert record["released"] == unreleased["released"]

    released = {**unreleased, "released": {"benchbox_version": "1.0", "fingerprint_version": 4}}
    for state, release, shipped in ((released, "1.0", 4), (unreleased, "1.1", 5)):
        with pytest.raises(SystemExit, match="Raise FINGERPRINT_VERSION"):
            updated_record(state, current, 4, release=release)
        assert updated_record(state, current, 5, release=release)["released"] == {
            "benchbox_version": release,
            "fingerprint_version": shipped,
        }
    after_release = updated_record(unreleased, current, 5, release="1.1")
    with pytest.raises(SystemExit, match="Raise FINGERPRINT_VERSION"):
        updated_record(after_release, {name: ["0", "0"] for name in current}, 5, release="1.1")
