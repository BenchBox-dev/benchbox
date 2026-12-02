from __future__ import annotations

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class TestClickBenchSnowflakeQ29Rewrite:
    def _q29(self, dialect: str) -> str:
        from benchbox.core.clickbench.benchmark import ClickBenchBenchmark

        return ClickBenchBenchmark().get_queries(dialect=dialect)["Q29"]

    def test_snowflake_q29_uses_capturing_group(self) -> None:
        bs = chr(92)
        q29 = self._q29("snowflake")
        assert "(?:" not in q29
        assert "(www" + bs * 2 + ".)?" in q29
        assert "'" + bs * 2 + "2'" in q29
