from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

VALIDATOR = Path(__file__).resolve().parents[3] / "results-data" / "validate_corpus.py"


@pytest.fixture(scope="module")
def corpus() -> ModuleType:
    spec = importlib.util.spec_from_file_location("validate_corpus_empty_evidence", VALIDATOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(query_id: str, rows: int, *, status: str = "SUCCESS", run_type: str = "measurement", **extra) -> dict:
    return {"id": query_id, "rows": rows, "status": status, "run_type": run_type, "ms": 1.0, "iter": 1, **extra}


def _bundle(tmp_path: Path, name: str, rows: list[dict], benchmark: str = "tpcds") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"benchmark": {"id": benchmark}, "queries": rows}), encoding="utf-8")
    return path


def _exemptions(corpus: ModuleType, queries=(), validators=()):
    return corpus.EmptyEvidenceExemptions(dict.fromkeys(queries, "reason"), dict.fromkeys(validators, "reason"))


def _check(status: str, expected: int | None, actual: int) -> dict:
    return {"status": status, "expected": expected, "actual": actual}


def test_query_empty_in_every_result_is_flagged(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0), _row("q2", 5)]),
        _bundle(tmp_path, "b.json", [_row("q1", 0, run_type="warmup"), _row("q2", 7)]),
    ]
    findings = corpus.empty_evidence_findings(bundles, _exemptions(corpus))
    assert findings.empty_queries == {"tpcds": ["q1"]}


def test_query_empty_in_only_some_results_is_not_flagged(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0)]),
        _bundle(tmp_path, "b.json", [_row("q1", 3)]),
    ]
    findings = corpus.empty_evidence_findings(bundles, _exemptions(corpus))
    assert findings.empty_queries == {}


def test_failed_and_skipped_runs_do_not_count_as_empty_results(corpus, tmp_path):
    bundles = [_bundle(tmp_path, "a.json", [_row("q1", 0, status="FAILED"), _row("q2", 0, status="SKIPPED")])]
    findings = corpus.empty_evidence_findings(bundles, _exemptions(corpus))
    assert findings.empty_queries == {}


def test_empty_query_is_scoped_to_its_benchmark(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0)], benchmark="tpch"),
        _bundle(tmp_path, "b.json", [_row("q1", 4)], benchmark="tpcds"),
    ]
    findings = corpus.empty_evidence_findings(bundles, _exemptions(corpus))
    assert findings.empty_queries == {"tpch": ["q1"]}


def test_exempted_query_and_wildcard_are_reported_as_exempt(corpus, tmp_path):
    bundles = [_bundle(tmp_path, "a.json", [_row("q1", 0), _row("q2", 0)], benchmark="tpch")]
    findings = corpus.empty_evidence_findings(bundles, _exemptions(corpus, queries=[("tpch", "q1")]))
    assert findings.empty_queries == {"tpch": ["q2"]}
    assert findings.exempt_queries == {"tpch": ["q1"]}
    findings = corpus.empty_evidence_findings(bundles, _exemptions(corpus, queries=[("tpch", "*")]))
    assert findings.empty_queries == {}
    assert findings.exempt_queries == {"tpch": ["q1", "q2"]}


def test_all_zero_validator_is_flagged(corpus, tmp_path):
    rows = [
        _row("q1", 0, row_count_validation=_check("PASSED", 0, 0)),
        _row("q2", 0, row_count_validation=_check("PASSED", 0, 0)),
    ]
    findings = corpus.empty_evidence_findings([_bundle(tmp_path, "a.json", rows)], _exemptions(corpus))
    assert findings.zero_validators == {"tpcds": ["a.json: all-zero counts"]}


def test_validator_with_only_skipped_checks_is_flagged_as_zero_checks(corpus, tmp_path):
    rows = [_row("q1", 5, row_count_validation=_check("SKIPPED", None, 5))]
    findings = corpus.empty_evidence_findings([_bundle(tmp_path, "a.json", rows)], _exemptions(corpus))
    assert findings.zero_validators == {"tpcds": ["a.json: zero checks"]}


def test_validator_with_a_real_check_is_not_flagged(corpus, tmp_path):
    rows = [
        _row("q1", 0, row_count_validation=_check("PASSED", 0, 0)),
        _row("q2", 4, row_count_validation=_check("PASSED", 4, 4)),
    ]
    findings = corpus.empty_evidence_findings([_bundle(tmp_path, "a.json", rows)], _exemptions(corpus))
    assert findings.zero_validators == {}


def test_result_without_validation_evidence_is_not_a_validator_finding(corpus, tmp_path):
    findings = corpus.empty_evidence_findings([_bundle(tmp_path, "a.json", [_row("q1", 2)])], _exemptions(corpus))
    assert findings.zero_validators == {}


def test_exempted_validator_result_is_reported_as_exempt(corpus, tmp_path):
    rows = [_row("q1", 5, row_count_validation=_check("SKIPPED", None, 5))]
    bundle = _bundle(tmp_path, "a.json", rows)
    findings = corpus.empty_evidence_findings([bundle], _exemptions(corpus, validators=["a.json"]))
    assert findings.zero_validators == {}
    assert findings.exempt_validators == {"tpcds": ["a.json: zero checks"]}


@pytest.mark.parametrize(
    "document",
    [
        {"queries": [], "validators": "none"},
        {"queries": [{"benchmark": "tpch", "query": "q1", "reason": " "}], "validators": []},
        {"queries": [], "validators": [{"result": "a.json"}]},
    ],
)
def test_malformed_exemptions_are_rejected(corpus, tmp_path, document):
    path = tmp_path / "exemptions.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(corpus.CorpusReadError):
        corpus.load_empty_evidence_exemptions(path)


def test_shipped_exemptions_load_with_reasons(corpus):
    exemptions = corpus.load_empty_evidence_exemptions()
    assert exemptions.queries and exemptions.validators
    assert all(reason.strip() for reason in [*exemptions.queries.values(), *exemptions.validators.values()])


def _run_main(corpus, monkeypatch, tmp_path, rows, cohorts, capsys):
    _bundle(tmp_path, "a.json", rows)
    monkeypatch.setattr(corpus, "unanonymized_bundle_errors", lambda bundles: [])
    monkeypatch.setattr(corpus, "cohort_platforms", lambda bundles: cohorts)
    monkeypatch.setattr(corpus, "cohort_recency", lambda bundles, as_of=None: (None, {}, []))
    monkeypatch.setattr(corpus, "format_recency_report", lambda *args, **kwargs: "")
    monkeypatch.setattr(corpus, "load_empty_evidence_exemptions", lambda path=None: _exemptions(corpus))
    status = corpus.main(tmp_path)
    return status, capsys.readouterr().out


def test_findings_do_not_change_a_passing_exit_status(corpus, monkeypatch, tmp_path, capsys):
    cohorts = {("tpcds", "1.0"): {"a", "b", "c"}}
    status, output = _run_main(corpus, monkeypatch, tmp_path, [_row("q1", 0)], cohorts, capsys)
    assert status == 0
    assert "Queries returning zero rows in every result: 1 flagged" in output


def test_findings_do_not_change_a_failing_exit_status(corpus, monkeypatch, tmp_path, capsys):
    cohorts = {("tpcds", "1.0"): {"a"}}
    status, output = _run_main(corpus, monkeypatch, tmp_path, [_row("q1", 0)], cohorts, capsys)
    assert status == 1
    assert "Queries returning zero rows in every result: 1 flagged" in output


def test_unreadable_exemptions_skip_the_report_without_failing(corpus, monkeypatch, tmp_path, capsys):
    def unreadable(path=None):
        raise corpus.CorpusReadError("ERROR reading exemptions")

    cohorts = {("tpcds", "1.0"): {"a", "b", "c"}}
    _bundle(tmp_path, "a.json", [_row("q1", 0)])
    monkeypatch.setattr(corpus, "unanonymized_bundle_errors", lambda bundles: [])
    monkeypatch.setattr(corpus, "cohort_platforms", lambda bundles: cohorts)
    monkeypatch.setattr(corpus, "cohort_recency", lambda bundles, as_of=None: (None, {}, []))
    monkeypatch.setattr(corpus, "format_recency_report", lambda *args, **kwargs: "")
    monkeypatch.setattr(corpus, "load_empty_evidence_exemptions", unreadable)
    assert corpus.main(tmp_path) == 0
    assert "WARN empty-evidence report skipped" in capsys.readouterr().out
