from __future__ import annotations

import pytest

from benchbox.core.results.database import _workload_metadata
from benchbox.core.results.query_workload_policy import bundle_query_workload_tag, stored_query_workload_tag
from tests.unit.core.results.test_database import create_test_result

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CORRECTED = {"qphds_at_size": 250.0, "throughput_test_2_start": "maintenance_test_end"}
TAG = "throughput-2-from-maintenance-end"


def _bundle(metrics: dict[str, object] | None) -> dict[str, object]:
    return {"benchmark": {"id": "tpcds", "scale_factor": 1.0}, "summary": {"tpc_metrics": metrics}}


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [(CORRECTED, TAG), ({"qphds_at_size": 250.0}, None), ({"throughput_test_2_start": ["x"]}, None), (None, None)],
)
def test_only_a_corrected_start_changes_the_benchmark_definition(
    metrics: dict[str, object] | None, expected: str | None
) -> None:
    assert bundle_query_workload_tag(_bundle(metrics)) == expected


@pytest.mark.parametrize(
    ("metric", "expected"), [("qph_at_size", TAG), ("power_at_size", None), ("geometric_mean", None)]
)
def test_a_stored_result_is_separated_only_for_the_score_the_start_changes(metric: str, expected: str | None) -> None:
    metadata = _workload_metadata(create_test_result(), _bundle(CORRECTED))

    assert stored_query_workload_tag("tpcds", metadata, metric) == expected
