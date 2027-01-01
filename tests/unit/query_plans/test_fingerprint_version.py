from __future__ import annotations

import pytest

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
    assert changed_plans(recorded["plans"], current) == [], RAISE_VERSION
    assert recorded["plans"].keys() == current.keys(), f"Recorded plans were added or edited. Run `{RECORD_COMMAND}`."
    assert parsers == {
        name for platform in registry.get_all_platforms() for _, name in registry.get_parser_versions(platform)
    }


def test_a_parser_change_is_recorded_only_under_a_new_version(monkeypatch):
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
    with pytest.raises(SystemExit, match="Raise FINGERPRINT_VERSION"):
        updated_record(recorded, current, FINGERPRINT_VERSION)
    record = updated_record(recorded, current, FINGERPRINT_VERSION + 1)
    assert changed_plans(record["plans"], current) == []
