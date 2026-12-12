from __future__ import annotations

from typing import Any

import pytest

from scripts.tuning_evidence import capture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_strip_settings_removes_the_trailing_clause() -> None:
    assert capture.strip_settings("SELECT 1 FROM t SETTINGS a = 1, b = 'x';") == "SELECT 1 FROM t"
    assert capture.strip_settings("SELECT 1 FROM t;") == "SELECT 1 FROM t"


def test_join_algorithms_reads_plan_lines() -> None:
    lines = ["  Join", "    Type: INNER Strictness: ALL Algorithm: ConcurrentHashJoin", "Algorithm: GraceHashJoin"]
    assert capture.join_algorithms(lines) == ["ConcurrentHashJoin", "GraceHashJoin"]


def test_coerce_turns_integers_into_numbers() -> None:
    assert capture.coerce("8") == 8
    assert capture.coerce("hash") == "hash"


class FakeClient:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: str, *args: Any, **kwargs: Any) -> list[Any]:
        self.statements.append(statement)
        if "grace_hash" in statement:
            raise RuntimeError("Code: 241 memory limit exceeded")
        if "FROM system.query_log" in statement:
            query_id = kwargs.get("query_id") or args[0]["ids"][0]
            return [(qid, "QueryFinish", 0, "", 1024, 5, 7, {}, {}, "q") for qid in args[0]["ids"]] or [query_id]
        return [(1,)] * 100


def test_sweep_records_pass_and_fail_per_candidate() -> None:
    client = FakeClient()
    results = capture.sweep(
        client,
        "db",
        "SELECT 1 SETTINGS join_algorithm = 'hash'",
        {"hash": {"join_algorithm": "hash"}, "grace": {"join_algorithm": "grace_hash"}},
        "t",
    )
    assert results["hash"]["ok"] is True and results["hash"]["rows"] == 100
    assert results["grace"]["ok"] is False and "241" in results["grace"]["error"]
    assert results["hash"]["peak_memory_bytes"] == 1024


def test_join_order_plans_are_explained_at_each_limit_and_keep_failures() -> None:
    client = FakeClient()
    plans = capture.explain_join_order_plans(client, "db", "SELECT 1 FROM t SETTINGS a = 1", (10, 0))
    assert list(plans) == [10, 0]
    explained = [statement for statement in client.statements if statement.startswith("EXPLAIN PLAN")]
    assert [("join_order_limit = 10" in s, "join_order_limit = 0" in s) for s in explained] == [
        (True, False),
        (False, True),
    ]
    assert all("SETTINGS a = 1" not in statement for statement in explained)
    assert plans[10]["plan"] and plans[10]["error"] is None


def test_failed_explain_keeps_the_error_and_the_logged_client_settings() -> None:
    class Failing(FakeClient):
        def execute(self, statement: str, *args: Any, **kwargs: Any) -> list[Any]:
            if statement.startswith("EXPLAIN"):
                raise RuntimeError("Code: 36 bad plan")
            if "FROM system.query_log" in statement:
                return [
                    (qid, "ExceptionBeforeStart", 36, "bad plan", 0, 0, 1, {"max_threads": "4"}, {}, "q")
                    for qid in args[0]["ids"]
                ]
            return super().execute(statement, *args, **kwargs)

    plan = capture.explain_algorithms(Failing(), "db", "SELECT 1", {})
    assert "bad plan" in plan["error"] and plan["algorithms"] == []
    assert plan["logged_settings"] == {"max_threads": "4"}


def test_logged_settings_drop_secret_names() -> None:
    record = capture.log_record(
        ("id", "QueryFinish", 0, "", 1, 1, 1, {"max_threads": "4", "password": "x", "force_primary_key": "1"}, {}, "q")
    )
    assert record["settings"] == {"max_threads": "4", "force_primary_key": "1"}


def test_candidates_needing_a_missing_setting_are_skipped_not_run() -> None:
    client = FakeClient()
    state = {"query_plan_optimize_join_order_limit": {"available": False, "value": None, "changed": False}}
    results = capture.sweep(
        client,
        "db",
        "SELECT 1",
        {"default": {}, "order": {"query_plan_optimize_join_order_limit": 0}},
        "t",
        state,
    )
    assert results["default"]["ok"] is True
    assert results["order"]["ok"] is None and "unavailable" in results["order"]["skipped"]
    assert not any("join_order_limit" in statement for statement in client.statements)
    plans = capture.explain_join_order_plans(client, "db", "SELECT 1", (10,), state)
    assert plans[10]["plan"] is None and plans[10]["skipped"]
