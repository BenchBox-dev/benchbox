from __future__ import annotations

import pytest

from tests.unit.sql_compat.test_core_sql_text_rewrite import (
    ACCEPTED,
    CORE_ROOT,
    REPO_ROOT,
    Finding,
    _excess,
    _stale,
    scan_source,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def scan_core() -> set[Finding]:
    findings: set[Finding] = set()
    for file in sorted(CORE_ROOT.rglob("*.py")):
        relative = file.relative_to(REPO_ROOT).as_posix()
        findings |= scan_source(file.read_text(encoding="utf-8"), relative)
    return findings


def test_core_has_no_unreviewed_sql_text_rewrite() -> None:
    unexpected = _excess(scan_core(), ACCEPTED)
    assert not unexpected, (
        "Query text must reach a platform through translate_sql_query, with translator gaps as named fork "
        "rewrites through apply_rewrite. New or additional text-level SQL rewriting found in benchbox/core:\n  "
        + "\n  ".join(unexpected)
    )


def test_core_allowlists_have_no_stale_entries() -> None:
    stale = _stale(scan_core(), ACCEPTED)
    assert not stale, "Lower or remove entries that no longer match the recorded count:\n  " + "\n  ".join(stale)
