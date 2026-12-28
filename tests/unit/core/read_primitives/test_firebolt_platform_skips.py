import pytest

from benchbox import ReadPrimitives
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import CompatibilityContext, Phase
from benchbox.sql_compat.registry import REGISTRY
from benchbox.sql_compat.rules.execution_filter.firebolt_read_primitives import FIREBOLT_READ_PRIMITIVES_SKIPS

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("platform_name", ["Firebolt (Core)", "Firebolt (Cloud)"])
def test_firebolt_platform_gate_refuses_unsupported_queries(platform_name):
    benchmark = ReadPrimitives(scale_factor=0.01)
    queries = benchmark.get_queries(dialect="postgres")
    tablesample = {query_id for query_id, sql in queries.items() if "TABLESAMPLE" in sql.upper()}

    assert tablesample
    skipped = set(benchmark.get_platform_skip_queries(platform_name))
    assert tablesample <= skipped
    assert "decimal_arithmetic" in skipped


def test_postgresql_keeps_tablesample_queries():
    assert ReadPrimitivesBenchmark(scale_factor=0.01).get_platform_skip_queries("PostgreSQL") == []


@pytest.mark.parametrize("query_id", sorted(FIREBOLT_READ_PRIMITIVES_SKIPS))
def test_firebolt_skip_is_registered_with_its_reason(query_id):
    decision = REGISTRY.resolve(
        CompatibilityContext(
            platform="firebolt",
            platform_version=None,
            benchmark="read_primitives",
            query_id=query_id,
            phase=Phase.EXECUTION_FILTER,
            mode="sql",
            dialect="postgres",
        )
    )

    assert decision is not None
    assert decision.action == CompatAction.SKIP_QUERY
    assert decision.reason == FIREBOLT_READ_PRIMITIVES_SKIPS[query_id]
