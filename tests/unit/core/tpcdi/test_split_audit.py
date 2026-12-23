from __future__ import annotations

from dataclasses import replace

import pytest

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit import audit_statements
from benchbox.core.tpcdi.platform_profile import SPLIT_AUDIT_MODIFICATION, profile_for
from benchbox.utils.dialect_utils import union_branch_texts

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_split_audit_checks_are_the_verbatim_parts_of_the_single_statement():
    profile = profile_for("duckdb")
    split = replace(profile, split_audit=True)
    (single,) = load_appendix_sql("audit", profile=profile).statements()

    checks = audit_statements(split)

    assert len(checks) == 130
    position = 0
    for check in checks:
        position = single.index(check, position) + len(check)
    assert SPLIT_AUDIT_MODIFICATION in split.approved_modifications
    assert audit_statements(profile) == [single]


def test_a_union_inside_a_check_or_a_string_does_not_split_it():
    sql = (
        "SELECT * FROM (SELECT 'union' AS a FROM (SELECT 1 UNION SELECT 2) AS t UNION SELECT 'b' AS a) AS q ORDER BY a"
    )

    assert union_branch_texts(sql, "duckdb") == [
        "SELECT 'union' AS a FROM (SELECT 1 UNION SELECT 2) AS t",
        "SELECT 'b' AS a",
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (SELECT 1 AS a UNION ALL SELECT 1) AS q ORDER BY a",
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2) AS q WHERE a = 1",
        "SELECT 1 UNION SELECT 2",
    ],
)
def test_statements_that_the_split_would_change_are_rejected(sql):
    with pytest.raises(ValueError):
        union_branch_texts(sql, "duckdb")
