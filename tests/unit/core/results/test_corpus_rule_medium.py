from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import replace

import pytest

from benchbox.core.results import corpus_rule as rule

pytestmark = [pytest.mark.unit, pytest.mark.medium]
BENCHMARKS = ("tpch", "tpcds", "tpcdi", "tpch_skew", "ssb", "unregistered_benchmark", None)
SCALES = (None, 0.5, 1.0, 5.0)
STREAMS = (None, 1, 99)
FLAGS = tuple(itertools.product((False, True), repeat=3))
PHASE_NAMES = (rule.PHASE_POWER, rule.PHASE_THROUGHPUT, rule.PHASE_REFRESH, rule.PHASE_OTHER_TIMED)
PHASE_SETS: tuple[frozenset[str] | None, ...] = (
    None,
    *(
        frozenset(name for name, present in zip(PHASE_NAMES, combination, strict=True) if present)
        for combination in itertools.product((False, True), repeat=len(PHASE_NAMES))
    ),
)


def all_facts() -> Iterator[rule.Facts]:
    for benchmark, scale, phases, streams, (gateway, defect, failed) in itertools.product(
        BENCHMARKS, SCALES, PHASE_SETS, STREAMS, FLAGS
    ):
        yield rule.Facts(benchmark, scale, phases, streams, gateway, defect, failed)


ITERATION_COUNTS = (None, 1, 2, 3, 4)


def test_single_iteration_is_a_label_only_for_every_combination() -> None:
    labelled = 0
    for facts in all_facts():
        for row_counts_checked, count in itertools.product((True, False), ITERATION_COUNTS):
            baseline = rule.derive_outcome(replace(facts, row_counts_checked=row_counts_checked))
            outcome = rule.derive_outcome(
                replace(facts, row_counts_checked=row_counts_checked, measured_iterations=count)
            )
            expected = (
                count is not None
                and count < 3
                and baseline.held_reason is None
                and baseline.class_name != rule.CLASS_UNDETERMINED
            )
            labels = (*baseline.labels, rule.SINGLE_ITERATION_LABEL) if expected else baseline.labels
            labelled += expected
            assert outcome == replace(baseline, labels=labels), (facts, count)
            assert rule.public_refusal_for_facts(replace(facts, measured_iterations=count)) == (
                rule.public_refusal_for_facts(facts)
            )
    assert labelled
