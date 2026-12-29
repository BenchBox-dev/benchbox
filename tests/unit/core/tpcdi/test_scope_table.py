from __future__ import annotations

import pytest

from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.core.tpcdi import scope_table
from benchbox.core.tpcdi.platform_profile import admitted_keys, tpcdi_profiles
from benchbox.core.tpcdi.scope_table import (
    FAMILY,
    NOT_EVALUATED,
    PLANNED,
    SUPPORTED,
    load_dispositions,
    scope_rows,
    scope_table_drift,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _row(platform: str, mode: str, entries: list[dict] | None = None):
    return next(row for row in scope_rows(entries) if (row.platform, row.mode) == (platform, mode))


def test_committed_table_matches_manifest_profiles_and_dispositions() -> None:
    assert scope_table_drift() is None


def test_every_manifest_platform_and_offered_mode_has_a_row() -> None:
    expected = {
        (entry.key, mode)
        for entry in PLATFORM_MANIFEST
        for mode, offered in (
            ("sql", entry.capabilities["supports_sql"]),
            ("dataframe", entry.capabilities["supports_dataframe"]),
        )
        if offered
    }
    assert {(row.platform, row.mode) for row in scope_rows()} == expected


def test_admitted_profiles_are_supported_with_their_version_and_passed_scale() -> None:
    for platform, mode in admitted_keys():
        profile = tpcdi_profiles()[(platform, mode)]
        row = _row(platform, mode)
        assert row.disposition == SUPPORTED
        assert row.detail.endswith(
            f" {profile.qualified_version}, largest scale factor passed {profile.largest_scale_passed:g}"
        )


def test_a_manifest_platform_without_a_decision_is_not_evaluated() -> None:
    entries = [entry for entry in load_dispositions() if entry["platform"] != "presto"]
    row = _row("presto", "sql", entries)
    assert (row.disposition, row.detail) == (NOT_EVALUATED, "")


def test_recorded_dispositions_render_their_detail() -> None:
    assert _row("presto", "sql").disposition == PLANNED
    assert "tpcdi-26-platform-presto-20261120" in _row("presto", "sql").detail
    family = _row("firebolt", "sql")
    assert family.disposition == FAMILY
    assert "postgresql" in family.detail and "tpcdi-local-family-coverage-20261220" in family.detail


def test_a_row_carries_every_mode_the_manifest_declares() -> None:
    assert _row("datafusion", "sql").declared_modes == ("sql", "dataframe")
    assert (_row("datafusion", "sql").disposition, _row("datafusion", "dataframe").disposition) == (
        SUPPORTED,
        SUPPORTED,
    )
    assert _row("polars", "dataframe").declared_modes == ("dataframe",)


def test_a_family_lead_must_share_the_dialect() -> None:
    entries = [entry for entry in load_dispositions() if entry["platform"] != "sqlite"]
    entries.append({"platform": "sqlite", "mode": "sql", "disposition": "family", "lead": "duckdb", "item": "x"})
    with pytest.raises(ValueError, match="share a SQL dialect"):
        scope_rows(entries)


def test_a_disposition_for_an_unknown_platform_is_rejected() -> None:
    with pytest.raises(ValueError, match="not a manifest platform"):
        scope_rows([{"platform": "nonesuch", "disposition": "blocked", "reason": "x"}])


def test_a_disposition_for_a_supported_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="remove its scope entry"):
        scope_rows([{"platform": "duckdb", "mode": "sql", "disposition": "planned", "item": "x"}])


def test_drift_is_reported_when_the_table_is_stale(tmp_path) -> None:
    stale = tmp_path / "table.md"
    stale.write_text(scope_table.render_scope_table().replace("| planned |", "| blocked |", 1), encoding="utf-8")
    assert scope_table_drift(stale) is not None
