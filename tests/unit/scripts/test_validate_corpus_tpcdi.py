from __future__ import annotations

import importlib.util
import json
from functools import cache
from pathlib import Path
from types import ModuleType

import pytest

from benchbox.core.results import corpus_rule
from tests.fixtures.tpcdi_result import CLOSED_STATUS, EXPERIMENTAL_STATUS, complete_payload, rule_data_with_status

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

VALIDATOR = Path(__file__).resolve().parents[3] / "results-data" / "validate_corpus.py"


@cache
def _validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("validate_corpus_tpcdi", VALIDATOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pin(validator: ModuleType, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    data = rule_data_with_status(status)
    monkeypatch.setattr(validator.CORPUS_RULE, "load_data", lambda *_args, **_kwargs: data)


def _open(validator: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    _pin(validator, monkeypatch, EXPERIMENTAL_STATUS)


@pytest.mark.parametrize("benchmark_id", ["tpcdi", "tpc_di"])
def test_the_primary_metric_is_tpc_di_rps_from_the_tpc_metrics(benchmark_id: str) -> None:
    validator = _validator()
    payload = {"benchmark": {"id": benchmark_id}, "summary": {"tpc_metrics": {"tpc_di_rps": 123}}}

    assert validator._primary_metric_value(payload, []) == 123
    assert validator._primary_metric_reason(payload, []) is None
    del payload["summary"]["tpc_metrics"]["tpc_di_rps"]
    assert validator._primary_metric_reason(payload, []) == "missing_primary_metric"
    payload["summary"]["tpc_metrics"]["tpc_di_rps"] = 0
    assert validator._primary_metric_reason(payload, []) == "non_positive_primary_metric"


@pytest.mark.parametrize("stored", [3, 3.0])
def test_the_cohort_scale_key_is_the_float_form_whatever_the_stored_number(stored: float) -> None:
    payload = complete_payload(stored)

    assert _validator()._cohort_key(payload) == ("tpcdi", "3.0")


def test_a_complete_bundle_is_rankable_only_when_the_status_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    validator = _validator()
    payload = complete_payload()
    _pin(validator, monkeypatch, CLOSED_STATUS)

    assert validator.exclusion_reason(payload) == "not_admitted_none"
    _open(validator, monkeypatch)
    assert validator.exclusion_reason(payload) is None
    assert validator.lane_reasons(payload) == {corpus_rule.LANE_OWN: None}


def test_every_shallow_tpcdi_cohort_is_documented_without_a_sidecar() -> None:
    validator = _validator()
    one = {("tpcdi", "3.0"): {"duckdb"}}
    two = {("tpcdi", "3.0"): {"duckdb", "datafusion"}}
    deep = {("tpcdi", "3.0"): {"duckdb", "datafusion", "polars"}}
    other = {("tpch", "3.0"): {"duckdb"}}

    assert validator.documented_shallow_cohorts([], one) == one
    assert validator.documented_shallow_cohorts([], two) == two
    assert validator.documented_shallow_cohorts([], deep) == {}
    assert validator.documented_shallow_cohorts([], other) == {}


def test_a_listed_cohort_stays_documented_while_its_results_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    validator = _validator()
    bundle = tmp_path / "flagged.json"
    bundle.write_text("{}", encoding="utf-8")
    key = ("tpchavoc", "0.1")
    monkeypatch.setattr(validator, "DOCUMENTED_SHALLOW_COHORTS", {key: frozenset({"bigquery", "datafusion"})})
    monkeypatch.setattr(validator, "sidecar_known_defects", lambda _bundle: ["defect"])
    monkeypatch.setattr(validator, "_cohort_key", lambda _payload: key)

    for platforms in ({"datafusion"}, {"bigquery", "datafusion"}):
        assert validator.documented_shallow_cohorts([bundle], {key: platforms}) == {key: platforms}
    assert validator.documented_shallow_cohorts([bundle], {key: {"duckdb"}}) == {}


@pytest.mark.parametrize("benchmark_id", ["tpcdi", "tpc_di"])
def test_a_single_platform_tpcdi_bundle_passes_the_corpus_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], benchmark_id: str
) -> None:
    validator = _validator()
    _open(validator, monkeypatch)
    payload = complete_payload()
    payload["benchmark"]["id"] = benchmark_id
    payload["export"] = {"anonymized": True}
    payload["platform"]["name"] = "DuckDB"
    (tmp_path / "tpcdi_sf3_duckdb.json").write_text(json.dumps(payload), encoding="utf-8")

    code = validator.main(tmp_path)

    output = capsys.readouterr().out
    assert code == 0, output
    assert "tpcdi SF=3.0" in output
    assert "DOCUMENTED SHALLOW" in output
