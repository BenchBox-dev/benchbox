from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark
from benchbox.core.tpchavoc.equivalence import (
    DATAFUSION_KNOWN_DIVERGENCES,
    _report,
    find_datafusion_divergences,
    find_postgres_divergences,
)
from benchbox.tpch import TPCH

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.tpchavoc,
]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


class _ScriptedConnection:
    def __init__(self, rows, overrides=None):
        self.rows = rows
        self.overrides = overrides or {}
        self.calls = 0

    def execute(self, sql):
        result = _Result(self.overrides.get(self.calls, self.rows))
        self.calls += 1
        return result


def _q1_row(flag, *, sum_qty="100.00", avg_qty="25.500000", count=4):
    return (
        flag,
        "F",
        Decimal(sum_qty),
        Decimal("200.00"),
        Decimal("190.00"),
        Decimal("197.00"),
        Decimal(avg_qty),
        Decimal("50.000000"),
        Decimal("0.050000"),
        count,
    )


CANONICAL = [_q1_row("A"), _q1_row("N")]
SCALE_ONLY = [_q1_row("A", avg_qty="25.5000009"), _q1_row("N", avg_qty="25.4999991")]


@pytest.fixture(scope="module")
def benchmarks(tmp_path_factory):
    output_dir = tmp_path_factory.mktemp("tpchavoc_gates")
    return TPCHavocBenchmark(output_dir=output_dir), TPCH(output_dir=output_dir)


def _datafusion_gate(benchmarks, variant_id, variant_rows):
    connection = _ScriptedConnection(CANONICAL, {4: SCALE_ONLY, 7: SCALE_ONLY, variant_id: variant_rows})
    divergences = find_datafusion_divergences(connection, *benchmarks, query_ids=[1])
    return _report(
        divergences,
        total=10,
        known=DATAFUSION_KNOWN_DIVERGENCES,
        engine_label="DataFusion",
        baseline_name="DATAFUSION_KNOWN_DIVERGENCES",
    )


@pytest.mark.parametrize("variant_id", [4, 7])
def test_datafusion_waiver_accepts_average_scale_differences(benchmarks, variant_id):
    assert _datafusion_gate(benchmarks, variant_id, SCALE_ONLY) == 0


@pytest.mark.parametrize("variant_id", [4, 7])
@pytest.mark.parametrize(
    "variant_rows",
    [
        pytest.param([_q1_row("A", sum_qty="101.00", avg_qty="25.5000009"), SCALE_ONLY[1]], id="wrong-sum"),
        pytest.param([_q1_row("A", avg_qty="25.500002"), SCALE_ONLY[1]], id="average-beyond-scale"),
        pytest.param([_q1_row("A", avg_qty="25.5000009", count=5), SCALE_ONLY[1]], id="wrong-count"),
        pytest.param(SCALE_ONLY[:1], id="missing-row"),
        pytest.param([*SCALE_ONLY, SCALE_ONLY[0]], id="extra-row"),
        pytest.param([_q1_row("R", avg_qty="25.5000009"), SCALE_ONLY[1]], id="wrong-group"),
        pytest.param(RuntimeError("engine failure"), id="error"),
    ],
)
def test_datafusion_waiver_rejects_other_differences(benchmarks, variant_id, variant_rows):
    assert _datafusion_gate(benchmarks, variant_id, variant_rows) == 1


def test_ordinary_postgres_runs_every_variant_skipped_on_postgres_extensions(benchmarks):
    query_ids = [5, 7, 9, 10, 11, 13]
    connection = _ScriptedConnection([("a", "b", 1)])

    assert find_postgres_divergences(connection, *benchmarks, query_ids=query_ids) == []
    assert connection.calls == len(query_ids) * 11
