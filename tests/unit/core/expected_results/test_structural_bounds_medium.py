from __future__ import annotations

import pytest

from benchbox.core.expected_results.row_count_references import QUERY_IDS
from benchbox.core.expected_results.structural_bounds import (
    StructuralBound,
    derive_structural_bound,
    structural_bound,
)
from tests.unit.core.expected_results.test_structural_bounds import SCALE_FACTOR, _tpcds_sql, _tpch_sql

pytestmark = [pytest.mark.unit, pytest.mark.medium]
SEEDS = (1001, 20261125)


def _obt_sql(instance, query_id: str, seed: int) -> str:
    return instance.get_query(query_id, seed=seed, scale_factor=SCALE_FACTOR, dialect="duckdb")


@pytest.fixture(scope="module")
def instances(tmp_path_factory):
    from benchbox.core.tpcds.benchmark.runner import TPCDSBenchmark
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpch.benchmark import TPCHBenchmark

    output = str(tmp_path_factory.mktemp("structural"))
    return {
        "tpch": (TPCHBenchmark(scale_factor=SCALE_FACTOR, output_dir=output), _tpch_sql),
        "tpcds": (TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=output), _tpcds_sql),
        "tpcds_obt": (TPCDSOBTBenchmark(scale_factor=SCALE_FACTOR, output_dir=output), _obt_sql),
    }


@pytest.mark.parametrize("benchmark_id", ["tpch", "tpcds", "tpcds_obt"])
def test_the_table_matches_the_generated_sql_of_every_template(instances, benchmark_id: str) -> None:
    instance, generate = instances[benchmark_id]
    mismatches = []
    for query_id in QUERY_IDS[benchmark_id]:
        recorded = structural_bound(benchmark_id, query_id)
        for seed in SEEDS:
            derived = derive_structural_bound(generate(instance, query_id, seed))
            expected = StructuralBound(limit=None if recorded.one_row else recorded.limit, one_row=recorded.one_row)
            if derived.one_row != expected.one_row or (not derived.one_row and derived.limit != expected.limit):
                mismatches.append((query_id, seed, recorded, derived))
    assert not mismatches
