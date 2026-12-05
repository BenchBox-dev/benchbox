from __future__ import annotations

import itertools
from dataclasses import replace

import pytest

from benchbox.core.results import corpus_rule as rule
from tests.unit.core.results.test_corpus_rule import all_facts

pytestmark = [pytest.mark.unit, pytest.mark.medium]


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
                and facts.benchmark != "tpcdi"
            )
            labels = (*baseline.labels, rule.SINGLE_ITERATION_LABEL) if expected else baseline.labels
            labelled += expected
            assert outcome == replace(baseline, labels=labels), (facts, count)
            assert rule.public_refusal_for_facts(replace(facts, measured_iterations=count)) == (
                rule.public_refusal_for_facts(facts)
            )
    assert labelled
