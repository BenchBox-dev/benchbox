from __future__ import annotations

import pytest

from benchbox.core.tpcds.power_test import (
    TPCDSPowerTest,
    TPCDSPowerTestConfig,
    _parse_tpcds_query_id,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Q10", (10, None)),
        ("q7", (7, None)),
        ("42", (42, None)),
        (99, (99, None)),
        (" Q3 ", (3, None)),
        ("14a", (14, "a")),
        ("Q39B", (39, "b")),
    ],
)
def test_parse_accepts_bare_and_q_prefixed_ids(raw, expected):
    assert _parse_tpcds_query_id(raw) == expected


@pytest.mark.parametrize("raw", ["", "Q", "Qx", "1.5", "query1", "a", "14c", "14ab", "5a"])
def test_parse_rejects_invalid_ids(raw):
    with pytest.raises(ValueError, match="Invalid TPC-DS query id"):
        _parse_tpcds_query_id(raw)


def test_build_queries_resolves_q_prefixed_subset():
    import logging

    test = TPCDSPowerTest.__new__(TPCDSPowerTest)
    test.config = TPCDSPowerTestConfig(query_subset=["Q10", "7"])
    test.logger = logging.getLogger(__name__)
    assert test._build_queries_to_execute([10]) == [(10, None), (7, None)]


class _Connection:
    def __init__(self, submitted):
        self.submitted = submitted

    def execute(self, sql):
        self.submitted.append(sql)
        return self

    def fetchall(self):
        return [(1,)]

    def close(self):
        pass


@pytest.mark.parametrize(
    ("subset", "expected"),
    [(["14b"], ["14b"]), (["Q14", "14a"], ["14", "14a"]), (["39B", "7", "23a"], ["39b", "7", "23a"])],
)
def test_power_run_submits_each_selected_statement_under_its_own_id(subset, expected):
    class Benchmark:
        def get_query(self, query_id, *, variant=None, **_kwargs):
            return f"select '{query_id}{variant or ''}'"

    submitted = []
    result = TPCDSPowerTest(
        benchmark=Benchmark(), connection_factory=lambda: _Connection(submitted), query_subset=subset
    ).run()

    assert result.errors == []
    assert [row["query_id"] for row in result.query_results] == expected
    assert submitted == [f"select '{statement}'" for statement in expected]
