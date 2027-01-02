from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from benchbox.core.tpcdi import audit, step_timings
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit import audit_statements, receipt_sha256, run_audit
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import SPLIT_AUDIT_MODIFICATION, profile_for
from benchbox.utils.dialect_utils import union_branch_texts

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_split_audit_checks_are_the_verbatim_parts_of_the_single_statement():
    profile = profile_for("duckdb")
    split = replace(profile, split_audit=True)
    appendix = load_appendix_sql("audit", profile=profile)
    (single,) = appendix.statements()

    checks = audit_statements(split, appendix)

    assert len(checks) == 130
    position = 0
    for check in checks:
        position = single.index(check, position) + len(check)
    assert SPLIT_AUDIT_MODIFICATION in split.approved_modifications
    assert audit_statements(profile, appendix) == [single]


@pytest.mark.parametrize("platform", ["postgresql", "databend"])
def test_guarded_audit_executes_the_approved_statement_sequence(platform):
    profile = profile_for(platform)
    appendix = load_appendix_sql("audit", profile=profile)
    (combined,) = appendix.statements()
    expected = union_branch_texts(combined, profile.dialect) if platform == "postgresql" else [combined]
    assert audit_statements(profile) == expected
    assert (SPLIT_AUDIT_MODIFICATION in profile.approved_modifications) == (platform == "postgresql")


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
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2) AS q JOIN t ON t.a = q.a",
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2) AS q, t",
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2) AS q EXCEPT SELECT 1",
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2) AS q ORDER BY a LIMIT 1",
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2 EXCEPT SELECT 1) AS q",
        "SELECT * FROM (SELECT 1 AS a INTERSECT SELECT 1 UNION SELECT 2) AS q",
        "SELECT * FROM (SELECT 1 AS a UNION DISTINCT SELECT 2) AS q",
        "SELECT * FROM (SELECT 1 AS a UNION SELECT 2 ORDER BY a LIMIT 1) AS q",
    ],
)
def test_statements_that_the_split_would_change_are_rejected(sql):
    with pytest.raises(ValueError):
        union_branch_texts(sql, "duckdb")


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _AuditHooks(TPCDIHooks):
    def __init__(self, parts):
        self.parts = parts
        self.calls = 0

    def execute(self, connection, sql, parameters=None):
        if parameters is not None and "latest_batch" in parameters:
            return _Result([])
        rows = self.parts.get(self.calls, [])
        self.calls += 1
        return _Result(rows)


@pytest.mark.parametrize("split_audit", [True, False])
def test_run_audit_reports_each_row_once_and_receipts_every_statement(monkeypatch, split_audit):
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))
    appendix = SimpleNamespace(
        statements=lambda: ["SELECT * FROM (SELECT 1 AS a UNION SELECT 2) AS q ORDER BY a"],
        stored_sha256="stored",
        pre_steps=(),
    )
    monkeypatch.setattr(audit, "load_appendix_sql", lambda *_, **__: appendix)
    profile = replace(profile_for("duckdb"), split_audit=split_audit)
    first = ("B check", 1, "OK", "first")
    second = ("A check", 1, "OK", "second")
    parts = {0: [first, second], 1: [first]} if split_audit else {0: [first, second]}

    outcome = run_audit(None, "unused", latest_batch=3, runtime=TPCDIRuntime(profile, _AuditHooks(parts)))

    assert [(result.test, result.description) for result in outcome.results] == [
        ("A check", "second"),
        ("B check", "first"),
    ]
    assert outcome.executed_sql_sha256 == receipt_sha256(audit_statements(profile, appendix), profile)


def test_the_audit_time_includes_the_supporting_query_after_the_statements(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))
    appendix = SimpleNamespace(statements=lambda: ["SELECT 1"], stored_sha256="stored", pre_steps=())
    monkeypatch.setattr(audit, "load_appendix_sql", lambda *_, **__: appendix)
    runtime = TPCDIRuntime(profile_for("duckdb"), _AuditHooks({0: [("A check", 1, "OK", "a")]}))
    step_timings.reset()

    run_audit(None, "unused", latest_batch=3, runtime=runtime)
    step_timings.write(tmp_path)

    entries = json.loads((tmp_path / step_timings.TIMINGS_FILE).read_text(encoding="utf-8"))
    assert [(entry["phase"], entry["step"]) for entry in entries if entry["part"] == "audit"] == [
        ("audit", "audit statement 0"),
        ("audit", "attributes_in_later_batches"),
    ]
