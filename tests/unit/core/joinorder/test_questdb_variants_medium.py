from __future__ import annotations

import pytest

from benchbox.core.joinorder.benchmark import JoinOrderBenchmark
from benchbox.core.joinorder.queries import JoinOrderQueryManager
from benchbox.sql_compat.rules.query_source.joinorder_variants import QUESTDB_VARIANTS

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.fixture(scope="module")
def joinorder_benchmark(tmp_path_factory: pytest.TempPathFactory) -> JoinOrderBenchmark:
    return JoinOrderBenchmark(scale_factor=1.0, output_dir=tmp_path_factory.mktemp("joinorder"))


def test_questdb_dialect_selects_the_variant_and_other_dialects_keep_the_canonical_text(
    joinorder_benchmark: JoinOrderBenchmark,
) -> None:
    assert joinorder_benchmark.get_query("16b", dialect="questdb") == QUESTDB_VARIANTS["16b"]
    assert joinorder_benchmark.get_queries(dialect="questdb")["17e"] == QUESTDB_VARIANTS["17e"]
    assert joinorder_benchmark.get_query("16b", dialect="duckdb") != QUESTDB_VARIANTS["16b"]
    assert joinorder_benchmark.get_query("16b") == JoinOrderQueryManager().get_query("16b")
    assert joinorder_benchmark.get_query("1a", dialect="questdb") == joinorder_benchmark.translate_query_text(
        JoinOrderQueryManager().get_query("1a"), "questdb"
    )
