import pytest

from benchbox.core.results.corpus_rule import TPCDI_RESULT_LABEL, derived_results_disclaimer
from benchbox.core.tpc_disclaimer import official_mode_disclaimer

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("benchmark_id", "label"),
    [("tpch", "TPC-H"), ("TPCDS", "TPC-DS")],
)
def test_official_mode_disclaimer_names_running_benchmark(benchmark_id, label):
    text = official_mode_disclaimer(benchmark_id)
    assert text == derived_results_disclaimer(label)
    assert f"do not comply with the {label} Specification" in text


@pytest.mark.parametrize("benchmark_id", ["tpcdi", "TPCDI"])
def test_tpcdi_disclaimer_is_the_owner_label(benchmark_id):
    assert official_mode_disclaimer(benchmark_id) == TPCDI_RESULT_LABEL


@pytest.mark.parametrize("benchmark_id", [None, "", "tpcxyz"])
def test_official_mode_disclaimer_is_generic_for_unknown_benchmarks(benchmark_id):
    text = official_mode_disclaimer(benchmark_id)
    assert "TPC-H" not in text
    assert "do not comply with the TPC Specification" in text
