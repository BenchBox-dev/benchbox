from __future__ import annotations

import pytest

from benchbox.core.plan_capture_phase import propagate_query_execution_metadata
from benchbox.core.results.query_execution import query_execution_from_legacy_dict

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_a_query_that_fails_after_returning_rows_can_still_be_recorded():
    row = {"query_id": "1", "success": False, "result_count": 0, "execution_time_seconds": 0.1}
    propagate_query_execution_metadata({"row_count_validation": {"status": "PASSED", "expected": 4, "actual": 4}}, row)

    assert query_execution_from_legacy_dict(row).rows_returned == 4


def test_propagate_query_execution_metadata_copies_plan_and_resource_usage():
    source = {
        "_plan_capture_key": "k1",
        "query_plan": "plan_obj",
        "plan_fingerprint": "fp1",
        "plan_fingerprint_normalized": "nfp1",
        "plan_capture_time_ms": 12.5,
        "resource_usage": {"bytes_billed": 1000, "bytes_processed": 500},
    }
    target = {}
    propagate_query_execution_metadata(source, target)
    assert target["_plan_capture_key"] == "k1"
    assert target["query_plan"] == "plan_obj"
    assert target["plan_fingerprint"] == "fp1"
    assert target["plan_fingerprint_normalized"] == "nfp1"
    assert target["plan_capture_time_ms"] == 12.5
    assert target["resource_usage"] == {"bytes_billed": 1000, "bytes_processed": 500}


def test_propagate_query_execution_metadata_ignores_missing_and_none():
    source = {"_plan_capture_key": None, "other": 123}
    target = {"existing": "val"}
    propagate_query_execution_metadata(source, target)
    assert target == {"existing": "val"}


def test_propagate_query_execution_metadata_carries_row_count_evidence_to_the_result_row():
    evidence = {"status": "PASSED", "expected": 3, "actual": 3}
    target = {}
    propagate_query_execution_metadata({"row_count_validation": evidence}, target)
    assert target == {"row_count_validation": evidence}
