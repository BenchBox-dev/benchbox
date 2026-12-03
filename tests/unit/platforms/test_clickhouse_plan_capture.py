from pathlib import Path

import pytest

from benchbox.core.query_plans.parsers.clickhouse import ClickHouseQueryPlanParser

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.usefixtures("chdb_probe_satisfied"),
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"

_PLAN_TEXT = (_FIXTURES / "clickhouse_explain_plan_sample.txt").read_text(encoding="utf-8")


class _FakeConn:
    def __init__(self, explain_rows=None):
        self._explain_rows = _PLAN_TEXT.splitlines() if explain_rows is None else explain_rows
        self.executed = []

    def execute(self, sql, params=None, query_id=None):
        self.executed.append(sql)
        if sql.strip().upper().startswith("EXPLAIN"):
            return [(line,) for line in self._explain_rows]
        return [(1,)]


class _OlderServerConn(_FakeConn):
    def __init__(self, rejected_option: str = "pretty", fallback_error: Exception | None = None, **kwargs):
        super().__init__(**kwargs)
        self._rejected_option = rejected_option
        self._fallback_error = fallback_error

    def execute(self, sql, params=None, query_id=None):
        if self._rejected_option in sql:
            self.executed.append(sql)
            raise RuntimeError(
                f'Code: 115. DB::Exception: Unknown setting "{self._rejected_option}" '
                "for EXPLAIN PLAN query. Supported settings: header, description, actions."
            )
        if self._fallback_error is not None and sql.strip().upper().startswith("EXPLAIN"):
            self.executed.append(sql)
            raise self._fallback_error
        return super().execute(sql, params, query_id)


class _ErrorConn(_FakeConn):
    def __init__(self, error: Exception, **kwargs):
        super().__init__(**kwargs)
        self._error = error

    def execute(self, sql, params=None, query_id=None):
        self.executed.append(sql)
        raise self._error


class _BrokenRows:
    def __iter__(self):
        raise ValueError("broken explain row stream")


class _BrokenRowsConn(_FakeConn):
    def execute(self, sql, params=None, query_id=None):
        self.executed.append(sql)
        return _BrokenRows()


def _make(mode, **kwargs):
    if mode == "local":
        from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

        return ClickHouseLocalAdapter(**kwargs)
    if mode == "server":
        from benchbox.platforms.clickhouse_server import ClickHouseServerAdapter

        return ClickHouseServerAdapter(**kwargs)
    from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

    return ClickHouseCloudAdapter(host="h", password="p", **kwargs)


ALL_MODES = ["local", "server", "cloud"]


class TestClickHouseParserWiring:
    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_parser_is_clickhouse(self, mode):
        adapter = _make(mode, capture_plans=True)
        assert isinstance(adapter.get_query_plan_parser(), ClickHouseQueryPlanParser)

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_get_query_plan_uses_explain_plan(self, mode):
        adapter = _make(mode, capture_plans=True)
        conn = _FakeConn()
        plan = adapter.get_query_plan(conn, "SELECT 1")
        assert plan is not None
        assert any("EXPLAIN PLAN" in sql.upper() for sql in conn.executed)
        assert "ReadFromMergeTree" in plan

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_get_query_plan_requests_the_classic_format_once(self, mode):
        conn = _FakeConn()
        _make(mode, capture_plans=True).get_query_plan(conn, "SELECT 1")
        explains = [sql for sql in conn.executed if sql.startswith("EXPLAIN")]
        assert explains == ["EXPLAIN PLAN actions = 0, pretty = 0, compact = 0 SELECT 1"]

    @pytest.mark.parametrize("mode", ALL_MODES)
    @pytest.mark.parametrize("rejected_option", ["pretty", "compact"])
    def test_get_query_plan_falls_back_when_the_server_rejects_the_classic_options(self, mode, rejected_option):
        conn = _OlderServerConn(rejected_option=rejected_option)
        plan = _make(mode, capture_plans=True).get_query_plan(conn, "SELECT 1")
        assert plan is not None
        assert "ReadFromMergeTree" in plan
        assert conn.executed == [
            "EXPLAIN PLAN actions = 0, pretty = 0, compact = 0 SELECT 1",
            "EXPLAIN PLAN SELECT 1",
        ]

    @pytest.mark.parametrize("mode", ALL_MODES)
    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("Code: 60. DB::Exception: Unknown table expression identifier 'missing'"),
            RuntimeError("Code: 115. DB::Exception: Unknown setting 'pretty'"),
            RuntimeError("Code: 115. DB::Exception: Unknown setting 'max_threads_typo'"),
        ],
    )
    def test_get_query_plan_does_not_retry_unrelated_errors(self, mode, error):
        conn = _ErrorConn(error)
        plan = _make(mode, capture_plans=True).get_query_plan(conn, "SELECT 1")
        assert plan is None
        assert conn.executed == ["EXPLAIN PLAN actions = 0, pretty = 0, compact = 0 SELECT 1"]

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_get_query_plan_does_not_retry_row_conversion_errors(self, mode):
        conn = _BrokenRowsConn()
        plan = _make(mode, capture_plans=True).get_query_plan(conn, "SELECT 1")
        assert plan is None
        assert conn.executed == ["EXPLAIN PLAN actions = 0, pretty = 0, compact = 0 SELECT 1"]

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_get_query_plan_returns_none_when_fallback_fails(self, mode):
        conn = _OlderServerConn(fallback_error=RuntimeError("Code: 60. DB::Exception: Unknown table"))
        plan = _make(mode, capture_plans=True).get_query_plan(conn, "SELECT 1")
        assert plan is None
        assert conn.executed == [
            "EXPLAIN PLAN actions = 0, pretty = 0, compact = 0 SELECT 1",
            "EXPLAIN PLAN SELECT 1",
        ]


class TestClickHouseExecuteQueryCapture:
    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_capture_adds_plan_fields(self, mode):
        adapter = _make(mode, capture_plans=True)
        result = adapter.execute_query(
            connection=_FakeConn(), query="SELECT 1", query_id="cq1", validate_row_count=False
        )
        assert result["status"] == "SUCCESS"
        assert result["query_plan"] is not None
        assert result["plan_fingerprint"] is not None
        assert result["query_plan"].plan_fingerprint == result["plan_fingerprint"]

    def test_no_capture_when_disabled_and_no_explain_issued(self):
        adapter = _make("local", capture_plans=False)
        conn = _FakeConn()
        result = adapter.execute_query(connection=conn, query="SELECT 1", query_id="cq2", validate_row_count=False)
        assert "query_plan" not in result or result.get("query_plan") is None

        assert not any("EXPLAIN" in sql.upper() for sql in conn.executed)

    def test_graceful_when_explain_empty(self):

        adapter = _make("local", capture_plans=True)
        result = adapter.execute_query(
            connection=_FakeConn(explain_rows=[]), query="SELECT 1", query_id="cq3", validate_row_count=False
        )
        assert result["status"] == "SUCCESS"
        assert "query_plan" not in result or result.get("query_plan") is None
