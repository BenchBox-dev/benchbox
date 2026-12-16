from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.results.result_digest import compute_result_digest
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
    assert capture.coerce("300.000") == 300
    assert capture.coerce("hash") == "hash"


class FakeClient:
    defaults = {capture.JOIN_ORDER_SETTING: 10, "join_algorithm": "parallel_hash"}

    def __init__(self, *, ignored_setting: str | None = None) -> None:
        self.statements: list[str] = []
        self.session = self.defaults.copy()
        self.ignored_setting = ignored_setting
        self.assignments: list[dict[str, Any]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.logged: dict[str, tuple[Any, ...]] = {}
        self.database: str | None = None
        self.connected = True

    def disconnect(self) -> None:
        self.session = self.defaults.copy()
        self.connected = False

    def execute(self, statement: str, *args: Any, **kwargs: Any) -> list[Any]:
        if not self.connected:
            self.connected = True
            if self.database is not None and not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", self.database):
                raise RuntimeError(f"Code: 81. Database {self.database} does not exist")
        if statement.lower().startswith("use "):
            self.database = statement[4:].strip()
        self.statements.append(statement)
        if statement.startswith("SET "):
            settings = {
                name.strip("`"): args[0][parameter[2:-2]]
                for name, _, parameter in (assignment.partition(" = ") for assignment in statement[4:].split(", "))
            }
            self.assignments.append(settings)
            self.session.update({k: v for k, v in settings.items() if k != self.ignored_setting})
            return []
        if "FROM system.settings" in statement:
            return [
                (k, str(self.session[k]), self.session[k] != self.defaults.get(k))
                for k in args[0]["names"]
                if k in self.session
            ]
        if statement == "SELECT version()":
            return [("25.8",)]
        if "FROM system.query_log" in statement:
            return [self.logged[qid] for qid in args[0]["ids"] if qid in self.logged]
        if query_id := kwargs.get("query_id"):
            self.executed.append((statement, self.session.copy()))
            if self.session["join_algorithm"] == "grace_hash":
                raise RuntimeError("Code: 241 memory limit exceeded")
            self.logged[query_id] = (query_id, "QueryFinish", 0, "", 1024, 5, 7, {}, {}, statement)
            return [(self.session[capture.JOIN_ORDER_SETTING],)]
        return []


def test_conflicting_terminal_records_cannot_be_resolved_by_row_order():
    client = FakeClient()
    client.logged = {
        "first": ("id", "ExceptionWhileProcessing", 241, "OOM", 0, 0, 1, {}, {}, "SELECT 1"),
        "last": ("id", "QueryFinish", 0, "", 0, 0, 1, {}, {}, "SELECT 1"),
    }
    with pytest.raises(ValueError, match="Ambiguous terminal"):
        capture.fetch_log(client, ["first", "last"])


def test_sweep_records_pass_and_fail_per_candidate() -> None:
    client = FakeClient()
    results = capture.sweep(
        client,
        "db",
        "SELECT 1 SETTINGS join_algorithm = 'hash'",
        {
            "hash": {"join_algorithm": "hash", capture.JOIN_ORDER_SETTING: 0},
            "grace": {"join_algorithm": "grace_hash"},
            "default": {},
        },
        "t",
    )
    assert results["hash"]["ok"] is True and results["hash"]["rows"] == 1
    assert results["hash"]["checksum"] == compute_result_digest([(0,)])
    assert results["default"]["rows"] == results["hash"]["rows"]
    assert results["default"]["checksum"] == compute_result_digest([(10,)])
    assert results["grace"]["ok"] is False and "241" in results["grace"]["error"]
    assert results["grace"]["checksum"] is None
    assert results["hash"]["peak_memory_bytes"] == 1024
    assert results["hash"]["effective_settings"] == client.executed[0][1]
    assert [state["join_algorithm"] for _, state in client.executed] == ["hash", "grace_hash", "parallel_hash"]
    assert all(state.items() >= capture.CAPTURE_LIMITS.items() for _, state in client.executed)
    assert client.session == client.defaults


def test_join_order_plans_are_explained_at_each_effective_limit_including_the_default() -> None:
    client = FakeClient()
    plans = capture.explain_join_order_plans(client, "db", "SELECT 1 FROM t SETTINGS a = 1", (10, 0))
    assert list(plans) == [10, 0]
    explained = [(statement, state) for statement, state in client.executed if statement.startswith("EXPLAIN PLAN")]
    assert [state[capture.JOIN_ORDER_SETTING] for _, state in explained] == [10, 0]
    assert [settings[capture.JOIN_ORDER_SETTING] for settings in client.assignments] == [10, 0]
    assert all(
        capture.JOIN_ORDER_SETTING not in statement and "SETTINGS a = 1" not in statement for statement, _ in explained
    )
    for limit, (_, state) in zip((10, 0), explained, strict=True):
        effective = plans[limit]["effective_settings"]
        assert effective[capture.JOIN_ORDER_SETTING] == limit
        assert effective.items() <= state.items()
    assert plans[10]["plan"] != plans[0]["plan"]
    assert client.session == client.defaults


def test_replay_uses_database_context_rather_than_setting_it() -> None:
    class DatabaseClient(FakeClient):
        def execute(self, statement: str, *args: Any, **kwargs: Any) -> list[Any]:
            if statement == "SELECT currentDatabase()":
                return [("test_db",)]
            return super().execute(statement, *args, **kwargs)

    client = DatabaseClient()
    result = capture.sweep(client, "test_db", "SELECT 1", {"default": {}}, "t", baseline={"database": "test_db"})
    assert result["default"]["ok"] is True
    assert result["default"]["effective_settings"]["database"] == "test_db"
    assert "USE test_db" in client.statements
    assert "database" not in client.assignments[0]


def test_capture_session_refuses_a_database_name_it_cannot_reconnect_to() -> None:
    record: dict[str, Any] = {"query_id": "q"}
    with pytest.raises(ValueError, match="Invalid database name"):
        capture._execute_in_capture_session(FakeClient(), "bench`db", "SELECT 1", {}, record)


def test_incorrect_readback_does_not_run_the_candidate_or_plan() -> None:
    client = FakeClient(ignored_setting=capture.JOIN_ORDER_SETTING)
    candidate = capture.sweep(client, "db", "SELECT 1", {"order": {capture.JOIN_ORDER_SETTING: 0}}, "t")["order"]
    plan = capture.explain_join_order_plans(client, "db", "SELECT 1", (0,))[0]
    assert candidate["ok"] is False and candidate["checksum"] is None
    assert plan["plan"] is None
    assert all(record["effective_settings"][capture.JOIN_ORDER_SETTING] == 10 for record in (candidate, plan))
    assert client.executed == []
    assert client.session == client.defaults


def test_report_uses_baseline_sql_and_preserves_execution_checksums() -> None:
    client = FakeClient()
    client.logged = {
        "tuned": ("tuned", "QueryFinish", 0, "", 1024, 5, 7, {}, {}, "SELECT 11"),
        "baseline": ("baseline", "QueryFinish", 0, "", 1024, 5, 7, {}, {}, "SELECT 22"),
    }
    report = capture.build_report(
        client,
        {
            "config": {"baseline": "reference"},
            "arms": {"tuned": {"database": "tuned_db"}, "reference": {"database": "db"}},
            "executions": [
                {"query": "5", "arm": "tuned", "phase": "warmup", "ok": True, "engine_query_id": "tuned"},
                {
                    "query": "5",
                    "arm": "reference",
                    "phase": "warmup",
                    "ok": True,
                    "accepted": True,
                    "checksum": "a",
                    "engine_query_id": "baseline",
                },
                {"query": "5", "arm": "reference", "phase": "timed", "ok": True, "accepted": False, "checksum": "b"},
                {"query": "5", "arm": "reference", "phase": "timed", "ok": False, "accepted": False},
            ],
        },
        "5",
        "abc",
        Path("harness.json"),
        candidates={"default": {}},
    )
    executed_sweep_sql = [statement for statement, _ in client.executed if not statement.startswith("EXPLAIN")]
    assert len(executed_sweep_sql) == 1 and executed_sweep_sql[0].startswith("SELECT 22")
    assert report["baseline"] == "reference"
    assert [(record["accepted"], record["checksum"]) for record in report["arms"]["reference"]["executions"]] == [
        (True, "a"),
        (False, "b"),
        (False, None),
    ]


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
