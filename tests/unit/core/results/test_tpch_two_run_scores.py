from __future__ import annotations

import pytest

from benchbox.core.results import corpus_rule, corpus_score
from tests.unit.core.results.tpch_two_run_fixture import STREAMS, two_run_bundle
from tests.unit.scripts.explorer_pipeline.conftest import combined_bundle

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_two_runs_report_the_lower_qphh() -> None:
    data = two_run_bundle(first=(300.0, 1000.0), second=(400.0, 2000.0))

    assert corpus_score.combined_score(data) == pytest.approx(300.0, abs=0.1)
    assert corpus_score.reported_run(data) == 1


def test_a_slower_second_run_is_the_reported_run_with_its_own_lanes() -> None:
    data = two_run_bundle(first=(400.0, 2000.0), second=(300.0, 1000.0))

    assert corpus_score.reported_run(data) == 2
    assert corpus_score.combined_score(data) == pytest.approx(300.0, abs=0.1)
    assert corpus_score.power_at_size(data) == pytest.approx(1000.0)
    assert corpus_score.power_at_size(data, 1) == pytest.approx(2000.0)
    assert corpus_score.throughput_at_size(data) == corpus_score.throughput_at_size(data, 2)
    assert corpus_score.throughput_at_size(data, 1) != corpus_score.throughput_at_size(data, 2)


def test_run_two_rows_never_mix_into_the_run_one_power_score() -> None:
    data = two_run_bundle(first=(300.0, 1000.0), second=(400.0, 5000.0))
    one_run = combined_bundle(benchmark="tpch", qph=300.0, power=1000.0)

    assert corpus_score.power_at_size(data, 1) == corpus_score.power_at_size(one_run)
    assert corpus_score.power_at_size(data, 2) == pytest.approx(5000.0)


def test_a_one_run_bundle_scores_exactly_as_before() -> None:
    data = combined_bundle(benchmark="tpch", qph=321.5, power=1234.5)

    assert corpus_score.reported_run(data) == 1
    assert corpus_score.power_at_size(data) == corpus_score.power_at_size(data, 1)
    assert corpus_score.throughput_at_size(data) == corpus_score.throughput_at_size(data, 1)
    assert corpus_score.combined_score(data) == pytest.approx(321.5)


def test_a_failed_second_run_withholds_the_composite() -> None:
    data = two_run_bundle()
    data["phases"]["power_test_2"]["refresh_functions"][1]["status"] = "FAILED"

    assert corpus_score.combined_score(data) is None
    assert corpus_score.reported_run(data) == 2


def test_second_run_refresh_sets_must_continue_after_the_first_run() -> None:
    data = two_run_bundle()
    data["phases"]["power_test_2"]["refresh_first_set"] = 2
    for function in data["phases"]["power_test_2"]["refresh_functions"]:
        function["update_set"] = 2

    assert corpus_score.combined_score(data) is None


def test_streams_are_the_smaller_run_and_refresh_must_be_clean_in_both() -> None:
    data = two_run_bundle()
    assert corpus_rule.facts_from_result(data).streams == STREAMS

    data["phases"]["throughput_test_2"]["stream_results"][1]["success"] = False
    assert corpus_rule.facts_from_result(data).streams == STREAMS - 1

    dirty = two_run_bundle()
    dirty["phases"]["throughput_test_2"]["refresh_stream"]["pairs"][0]["status"] = "FAILED"
    assert corpus_rule._tpch_refresh_clean(dirty["phases"]) is False
    assert corpus_rule._refresh_failed(dirty) is True
    assert corpus_rule._tpch_refresh_clean(two_run_bundle()["phases"]) is True


def test_non_official_one_run_bundle_keeps_its_class() -> None:
    data = combined_bundle(benchmark="tpch", qph=300.0, power=1000.0)

    assert corpus_rule.tpch_runs(data) == (1,)
    assert corpus_rule.derive_outcome(corpus_rule.facts_from_result(data)).class_name == (
        corpus_rule.derive_outcome(corpus_rule.facts_from_result(two_run_bundle())).class_name
    )
