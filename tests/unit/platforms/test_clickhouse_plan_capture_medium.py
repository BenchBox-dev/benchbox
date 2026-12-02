import pytest

from tests.unit.platforms.test_clickhouse_plan_capture import ALL_MODES, _FakeConn, _make

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.usefixtures("chdb_probe_satisfied"),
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
