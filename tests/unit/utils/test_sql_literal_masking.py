from __future__ import annotations

import re

import pytest

from benchbox.utils.dialect_utils import mask_literals_and_comments, replace_outside_literals

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORD = re.compile(r"\bold\b")


@pytest.mark.parametrize(
    ("dialect", "sql", "expected"),
    [
        ("bigquery", "SELECT 'old', old", "SELECT 'old', new"),
        ("bigquery", "SELECT 'it\\'s old', old", "SELECT 'it\\'s old', new"),
        ("bigquery", "SELECT '''it's old''', old", "SELECT '''it's old''', new"),
        ("bigquery", 'SELECT "it\'s old", old', 'SELECT "it\'s old", new'),
        ("bigquery", "SELECT 1 # don't old\n, old", "SELECT 1 # don't old\n, new"),
        ("clickhouse", "SELECT 'it''s old', old", "SELECT 'it''s old', new"),
        ("clickhouse", "SELECT $$old$$, old", "SELECT $$old$$, new"),
        ("snowflake", "SELECT 1 -- don't old\n, old /* old */", "SELECT 1 -- don't old\n, new /* old */"),
        ("snowflake", 'SELECT "old col", old', 'SELECT "old col", new'),
        ("snowflake", "SELECT 'old", "SELECT 'old"),
        ("clickhouse", "EXPLAIN PLAN SELECT 'old', old; SELECT old", "EXPLAIN PLAN SELECT 'old', new; SELECT new"),
        ("snowflake", "EXPLAIN SELECT old, 'old'", "EXPLAIN SELECT new, 'old'"),
    ],
)
def test_only_code_is_rewritten(dialect: str, sql: str, expected: str) -> None:
    assert replace_outside_literals(WORD, "new", sql, dialect) == expected


def test_a_rejected_match_does_not_hide_a_later_one() -> None:
    pattern = re.compile(r"old[^;]*?x")
    assert replace_outside_literals(pattern, "new", "SELECT 'old', old, x", "bigquery") == "SELECT 'old', new"


def test_mask_keeps_every_offset() -> None:
    assert mask_literals_and_comments("SELECT 'a b', `t`", "bigquery") == "SELECT ''''', `t`"
