from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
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
