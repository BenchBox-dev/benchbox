from __future__ import annotations

import pytest

from tests.unit.core.clickbench.test_clickbench_csv_dialect import q29_query

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class TestClickBenchSnowflakeQ29Rewrite:
    def test_snowflake_q29_uses_capturing_group(self) -> None:
        bs = chr(92)
        q29 = q29_query("snowflake")
        assert "(?:" not in q29
        assert "(www" + bs * 2 + ".)?" in q29
        assert "'" + bs * 2 + "2'" in q29
