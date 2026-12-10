from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.tpcds.power_test import TPCDSPowerTest, TPCDSPowerTestConfig
from benchbox.core.tpcds.query_templates import MULTI_PART_QUERY_IDS

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class _Manager:
    def get_query(self, query_id, **kwargs):
        return f"select {query_id}"

    def validate_query_id(self, query_id):
        return query_id == "14a"


def test_preflight_sequence_contains_every_multi_part_query_part():
    test = TPCDSPowerTest.__new__(TPCDSPowerTest)
    test.config = TPCDSPowerTestConfig(seed=1)
    test.benchmark = SimpleNamespace(query_manager=_Manager())

    sequence = test._build_query_sequence(sorted(MULTI_PART_QUERY_IDS) + [1])

    for query_id in MULTI_PART_QUERY_IDS:
        assert (query_id, "a") in sequence
        assert (query_id, "b") in sequence
        assert (query_id, None) not in sequence
    assert (1, None) in sequence
