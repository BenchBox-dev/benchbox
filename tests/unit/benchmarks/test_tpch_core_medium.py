import unittest
from pathlib import Path
from unittest import mock

import pytest

from benchbox import TPCH

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestTPCHInterface:
    @pytest.fixture
    def tpch(self, small_scale_factor: float, temp_dir: Path) -> TPCH:
        with mock.patch("benchbox.core.tpch.generator.TPCHDataGenerator._find_or_build_dbgen") as mock_build:
            mock_build.return_value = temp_dir / "dbgen"
            return TPCH(scale_factor=small_scale_factor, output_dir=temp_dir, parallel=1)

    def test_get_queries(self, tpch: TPCH) -> None:

        queries = tpch.get_queries()

        assert len(queries) == 22
        for i in range(1, 23):
            query_id = str(i)
            assert query_id in queries
            assert isinstance(queries[query_id], str)
            assert queries[query_id].strip()

            if i == 1:
                assert "lineitem" in queries[query_id].lower()
                assert "group by" in queries[query_id].lower()
            elif i == 3:
                assert "customer" in queries[query_id].lower()
                assert "orders" in queries[query_id].lower()
                assert "lineitem" in queries[query_id].lower()


if __name__ == "__main__":
    unittest.main()
