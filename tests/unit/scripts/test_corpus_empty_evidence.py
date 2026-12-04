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


def _bundle(tmp_path: Path, name: str, rows: list[dict], benchmark: str = "tpcds", phase: str | None = None) -> Path:
    path = tmp_path / name
    payload = {"benchmark": {"id": benchmark}, "queries": rows}
    if phase is not None:
        payload["phases"] = {"validation": {"status": phase}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _exemptions(corpus: ModuleType, queries=(), validators=()):
    return corpus.EmptyEvidenceExemptions(dict.fromkeys(queries, "reason"), dict.fromkeys(validators, "reason"))


def _check(status: str, expected: int | None, actual: int) -> dict:
    return {"status": status, "expected": expected, "actual": actual}


def _findings(corpus, bundles, **exempt):
    return corpus.empty_evidence_findings(bundles, _exemptions(corpus, **exempt))


def test_query_empty_in_every_result_is_flagged(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0), _row("q2", 5)]),
        _bundle(tmp_path, "b.json", [_row("q1", 0, run_type="warmup"), _row("q2", 7)]),
    ]
    queries = _findings(corpus, bundles).queries
    assert queries[corpus.QUERY_EMPTY] == {"tpcds": ["q1"]}
    assert queries[corpus.QUERY_RETURNED_ROWS] == {"tpcds": ["q2"]}


def test_query_empty_in_only_some_results_is_not_flagged(corpus, tmp_path):
    bundles = [_bundle(tmp_path, "a.json", [_row("q1", 0)]), _bundle(tmp_path, "b.json", [_row("q1", 3)])]
    queries = _findings(corpus, bundles).queries
    assert corpus.QUERY_EMPTY not in queries
    assert queries[corpus.QUERY_RETURNED_ROWS] == {"tpcds": ["q1"]}


def test_query_without_a_successful_counted_run_is_unknown_not_empty(corpus, tmp_path):
    bundles = [_bundle(tmp_path, "a.json", [_row("q1", 0, status="FAILED"), _row("q2", 0, status="SKIPPED")])]
    queries = _findings(corpus, bundles).queries
    assert corpus.QUERY_EMPTY not in queries
    assert queries[corpus.QUERY_NO_USABLE_RUN] == {"tpcds": ["q1", "q2"]}


def test_failed_run_does_not_hide_an_empty_successful_run(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0, status="FAILED")]),
        _bundle(tmp_path, "b.json", [_row("q1", 0)]),
    ]
    assert _findings(corpus, bundles).queries[corpus.QUERY_EMPTY] == {"tpcds": ["q1"]}


def test_empty_query_is_scoped_to_its_benchmark(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0)], benchmark="tpch"),
        _bundle(tmp_path, "b.json", [_row("q1", 4)], benchmark="tpcds"),
    ]
    assert _findings(corpus, bundles).queries[corpus.QUERY_EMPTY] == {"tpch": ["q1"]}


def test_exempted_query_and_wildcard_are_reported_as_exempt(corpus, tmp_path):
    bundles = [_bundle(tmp_path, "a.json", [_row("q1", 0), _row("q2", 0)], benchmark="tpch")]
    queries = _findings(corpus, bundles, queries=[("tpch", "q1")]).queries
    assert queries[corpus.QUERY_EMPTY] == {"tpch": ["q2"]}
    assert queries[corpus.EXEMPT] == {"tpch": ["q1"]}
    queries = _findings(corpus, bundles, queries=[("tpch", "*")]).queries
    assert corpus.QUERY_EMPTY not in queries
    assert queries[corpus.EXEMPT] == {"tpch": ["q1", "q2"]}


def _category(corpus, tmp_path, rows, phase=None, **exempt):
    validators = _findings(corpus, [_bundle(tmp_path, "a.json", rows, phase=phase)], **exempt).validators
    assert sum(len(names) for items in validators.values() for names in items.values()) == 1
    return next((category, items["tpcds"]) for category, items in validators.items())


def test_all_zero_validator_is_flagged(corpus, tmp_path):
    rows = [
        _row("q1", 0, row_count_validation=_check("PASSED", 0, 0)),
        _row("q2", 0, row_count_validation=_check("PASSED", 0, 0)),
    ]
    assert _category(corpus, tmp_path, rows, phase="PASSED") == (corpus.VALIDATOR_ALL_ZERO, ["a.json"])


def test_known_zero_check_beside_a_nonzero_check_is_a_recorded_check(corpus, tmp_path):
    rows = [
        _row("q1", 0, row_count_validation=_check("PASSED", 0, 0)),
        _row("q2", 4, row_count_validation=_check("PASSED", 4, 4)),
    ]
    assert _category(corpus, tmp_path, rows, phase="PASSED") == (corpus.VALIDATOR_CHECKED, ["a.json"])


def test_skipped_checks_without_a_not_run_declaration_are_zero_checks(corpus, tmp_path):
    rows = [_row("q1", 5, row_count_validation=_check("SKIPPED", None, 5))]
    assert _category(corpus, tmp_path, rows, phase="PASSED") == (corpus.VALIDATOR_ZERO_CHECKS, ["a.json"])


def test_validation_declared_not_run_is_not_a_finding(corpus, tmp_path):
    rows = [_row("q1", 5, row_count_validation=_check("SKIPPED", None, 5))]
    assert _category(corpus, tmp_path, rows, phase="NOT_RUN") == (corpus.VALIDATOR_NOT_RUN, ["a.json"])


def test_phase_level_status_without_query_checks_is_not_a_finding(corpus, tmp_path):
    assert _category(corpus, tmp_path, [_row("q1", 2)], phase="PASSED") == (corpus.VALIDATOR_PHASE_ONLY, ["a.json"])


def test_result_without_any_validation_evidence_is_unavailable(corpus, tmp_path):
    assert _category(corpus, tmp_path, [_row("q1", 2)]) == (corpus.VALIDATOR_UNAVAILABLE, ["a.json"])


def test_exempted_validator_result_is_reported_as_exempt(corpus, tmp_path):
    rows = [_row("q1", 5, row_count_validation=_check("SKIPPED", None, 5))]
    category = _category(corpus, tmp_path, rows, phase="PASSED", validators=["a.json"])
    assert category == (corpus.EXEMPT, ["a.json: zero checks"])


def test_categories_reconcile_with_the_denominators(corpus, tmp_path):
    bundles = [
        _bundle(tmp_path, "a.json", [_row("q1", 0), _row("q2", 3)], phase="PASSED"),
        _bundle(tmp_path, "b.json", [_row("q3", 0, status="FAILED")], phase="NOT_RUN"),
        _bundle(tmp_path, "c.json", [_row("q1", 0, row_count_validation=_check("PASSED", 0, 0))]),
        _bundle(tmp_path, "d.json", [_row("q4", 0)]),
    ]
    findings = _findings(corpus, bundles, queries=[("tpcds", "q4")])
    validator_total = sum(len(names) for items in findings.validators.values() for names in items.values())
    query_total = sum(len(ids) for items in findings.queries.values() for ids in items.values())
    assert findings.result_count == validator_total == 4
    assert query_total == 4
    assert set(findings.queries) == {
        corpus.QUERY_EMPTY,
        corpus.QUERY_RETURNED_ROWS,
        corpus.QUERY_NO_USABLE_RUN,
        corpus.EXEMPT,
    }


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
    assert exemptions.queries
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
    assert "empty in every result 1" in output
    assert "over 1 results" in output


def test_findings_do_not_change_a_failing_exit_status(corpus, monkeypatch, tmp_path, capsys):
    cohorts = {("tpcds", "1.0"): {"a"}}
    status, output = _run_main(corpus, monkeypatch, tmp_path, [_row("q1", 0)], cohorts, capsys)
    assert status == 1
    assert "empty in every result 1" in output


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
