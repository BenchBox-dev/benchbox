from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import benchbox.cli.commands.publish as publish_mod
from benchbox.cli.commands.publish import publish_bundle
from benchbox.core.results.exporter import ResultExporter
from benchbox.validation.bundle import find_public_path_leaks
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LEAK_TEXT = "Scan /Users/synthetic-user/data/lineitem.parquet"
LEAK_RAW = "EXPLAIN reading /home/synthetic-user/warehouse/orders.parquet"
LEAK_ERROR = "failed opening D:\\synthetic\\data\\part.tbl"
SAFE_ERROR = "relation main.part does not exist"


def _plans_payload() -> dict:
    return {
        "queries": {
            "Q1": {
                "plan": {
                    "query_id": "Q1",
                    "platform": "duckdb",
                    "raw_explain_output": LEAK_TEXT,
                    "logical_root": {"operator_id": "1", "operator_type": "Scan", "table_name": "lineitem"},
                    "plan_fingerprint": "f" * 16,
                },
                "plan_fingerprint": "f" * 16,
            },
            "Q2": {
                "plan": {
                    "query_id": "Q2",
                    "platform": "duckdb",
                    "raw_explain_output": LEAK_RAW,
                    "logical_root": {"operator_id": "1", "operator_type": "Scan", "table_name": "orders"},
                }
            },
        },
        "errors": {"Q3": SAFE_ERROR},
    }


def _source(tmp_path: Path, plans: dict | None, test_type: str | None = None) -> Path:
    result = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="TPC-H",
        platform="duckdb",
        scale_factor=1.0,
        execution_id="boundary-exec",
        timestamp=datetime(2026, 10, 9, 12, 0, 0),
        duration_seconds=3.0,
        total_queries=2,
        successful_queries=2,
        query_results=[
            {
                "query_id": query_id,
                "execution_time": 1.0,
                "run_type": "measurement",
                "status": "SUCCESS",
                "rows_returned": 4,
                **({"test_type": test_type, "stream_id": 0} if test_type else {}),
            }
            for query_id in ("Q1", "Q2")
        ],
        validation_status="PASSED",
        validation_details={},
    )
    source = ResultExporter(output_dir=tmp_path / "local", anonymize=True).export_result(result, ["json"])["json"]
    if plans is not None:
        (source.parent / (source.stem + ".plans.json")).write_text(json.dumps(plans), encoding="utf-8")
    return source


@pytest.fixture(autouse=True)
def _salt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENCHBOX_MACHINE_ID_SALT", "boundary-test-salt")


def test_legacy_plans_companion_is_sanitized_before_publication(tmp_path: Path) -> None:
    source = _source(tmp_path, _plans_payload())
    original = (source.parent / (source.stem + ".plans.json")).read_bytes()
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None

    published = target / (source.stem + ".plans.json")
    text = published.read_text(encoding="utf-8")
    assert "synthetic" not in text
    payload = json.loads(text)
    assert find_public_path_leaks(payload) == []
    assert payload["queries"]["Q1"]["plan_fingerprint"] == "f" * 16
    assert payload["queries"]["Q1"]["plan"]["plan_fingerprint"] == "f" * 16
    assert set(payload["queries"]) == {"Q1", "Q2"}
    assert payload["errors"] == [{"error": "Plan capture failed; details withheld."}]
    assert (source.parent / (source.stem + ".plans.json")).read_bytes() == original


@pytest.mark.parametrize(
    "entry",
    [
        {"plan_format": "text", "plan": {"platform": "polars", "plan_text": 'DF ["a"]; PROJECT */1 COLUMNS'}},
        {"plan": "engine exception token=synthetic"},
        {"plan": {"plan_text": LEAK_TEXT}},
        {"plan_format": "dag", "plan": {"plan_data": {"optimized_plan": "private"}}},
    ],
)
def test_publish_refuses_raw_plans_even_with_anonymized_marker(tmp_path, monkeypatch, entry):
    source = _source(tmp_path, {"queries": {"Q1": entry}})
    target = tmp_path / "published"
    printed = []
    monkeypatch.setattr(publish_mod.console, "print", lambda *a, **_k: printed.append(str(a[0])))

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is None
    assert not target.exists() or not list(target.iterdir())
    assert "Raw engine plan text" in "\n".join(printed)
    assert "synthetic" not in "\n".join(printed)


def test_safe_plans_companion_passes_through_byte_identical(tmp_path: Path) -> None:
    safe = {
        "queries": {
            "Q1": {
                "plan": {
                    "query_id": "Q1",
                    "platform": "duckdb",
                    "logical_root": {"operator_id": "1", "operator_type": "Scan", "table_name": "lineitem"},
                }
            }
        },
        "errors": {},
    }
    source = _source(tmp_path, safe)
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None

    name = source.stem + ".plans.json"
    assert (target / name).read_bytes() == (source.parent / name).read_bytes()


def test_missing_companion_publishes_main_only(tmp_path: Path) -> None:
    source = _source(tmp_path, None)
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None
    assert [p.name for p in target.glob("*.json")] == [source.name]


def test_residual_leak_publishes_nothing_and_diagnostic_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path, _plans_payload())
    monkeypatch.setattr(publish_mod, "public_plans_payload", lambda payload, roots=(), primary=None: payload)
    printed: list[str] = []
    monkeypatch.setattr(publish_mod.console, "print", lambda *a, **_k: printed.append(str(a[0])))
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is None

    assert not target.exists() or list(target.iterdir()) == []
    output = "\n".join(printed)
    assert ".plans.json" in output
    assert "queries.Q1.plan.raw_explain_output" in output
    assert "synthetic" not in output


@pytest.mark.parametrize("marked", [False, True])
def test_publish_withholds_missing_root_and_private_diagnostics(tmp_path: Path, marked: bool) -> None:
    message = "failed at 192.0.2.1 synthetic@example.invalid https://endpoint.invalid"
    plans = {
        "queries": {"Q1": {"plan": {"query_id": "Q1", "platform": "duckdb", "logical_root": None}}},
        "errors": [{"query_id": "Q2", "error": message, "reason": "timeout"}],
        "plans_captured": 1,
        "capture_failures": 1,
    }
    source = _source(tmp_path, plans)
    main = json.loads(source.read_bytes())
    main["export"]["anonymized"] = marked
    source.write_text(json.dumps(main), encoding="utf-8")

    staged, scratch = publish_mod._redacted_publish_source(source)
    try:
        assert staged is not None
        public = json.loads(staged.with_suffix(".plans.json").read_bytes())
        assert public["queries"] == {}
        assert (public["plans_captured"], public["capture_failures"]) == (0, 2)
        assert [e["reason"] for e in public["errors"]] == ["timeout", "raw_plan_withheld"]
        assert {e["error"] for e in public["errors"]} == {"Plan capture failed; details withheld."}
    finally:
        if scratch:
            scratch.cleanup()


def test_companion_errors_cannot_hide_behind_primary_query_rows() -> None:
    from benchbox.validation.bundle import unanonymized_plans_findings

    payload = {"queries": [], "errors": {"Q1": "private diagnostic"}}
    assert unanonymized_plans_findings(payload) == ["errors contains private plan capture diagnostics"]
    assert unanonymized_plans_findings(payload, primary=payload) == []
    assert unanonymized_plans_findings({"errors": {"192.0.2.1": "Plan capture failed; details withheld."}})


def test_publication_withholds_unsafe_error_keys_without_losing_failures(tmp_path: Path) -> None:
    from benchbox.validation.bundle import PUBLIC_PLAN_ERROR, unanonymized_plans_findings

    errors = dict.fromkeys(
        ["Q1", "Authorization: Bearer synthetic-example", "synthetic-private-column"], PUBLIC_PLAN_ERROR
    )
    plans = {"queries": {}, "errors": errors, "capture_failures": 3}
    source = _source(tmp_path, plans)
    primary = json.loads(source.read_bytes())
    assert unanonymized_plans_findings(plans, primary=primary)
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None

    published = json.loads((target / (source.stem + ".plans.json")).read_bytes())
    assert published["capture_failures"] == 3
    assert published["errors"] == [
        {"query_id": "Q1", "error": PUBLIC_PLAN_ERROR},
        {"error": PUBLIC_PLAN_ERROR},
        {"error": PUBLIC_PLAN_ERROR},
    ]
    assert not unanonymized_plans_findings(published, primary=primary)


def test_errors_only_leak_is_redacted_before_publication(tmp_path: Path) -> None:
    plans = _plans_payload()
    plans["errors"]["Q3"] = LEAK_ERROR
    source = _source(tmp_path, plans)
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None

    published = json.loads((target / (source.stem + ".plans.json")).read_text(encoding="utf-8"))
    assert "synthetic" not in json.dumps(published)
    assert published["errors"] == [{"error": "Plan capture failed; details withheld."}]
    assert find_public_path_leaks(published) == []


@pytest.mark.parametrize("marked", [False, True])
def test_public_plan_diagnostics_survive_final_staging_without_private_text(tmp_path: Path, marked: bool) -> None:
    from benchbox.cli.commands.submit import _stage_submission_bundle
    from benchbox.core.publishing.bundle_publisher import _validate_source_bundle_for_publication
    from benchbox.core.results.anonymization import AnonymizationConfig, AnonymizationManager
    from benchbox.core.results.loader import load_result_file
    from benchbox.validation.bundle import unanonymized_plans_findings

    source = _source(tmp_path, None)
    result, _ = load_result_file(source)
    scope = {"query_id": "Q1", "reason": "explain_failed", "iteration": 1, "stream_id": 0}
    message = "192.0.2.1 synthetic@example.invalid https://endpoint.invalid Bearer synthetic-sentinel"
    result.query_results[0]["plan_capture_error"] = message
    result.plan_capture_errors = [{**scope, "error": message}]
    result.plan_capture_failures = 1
    expected = [{**scope, "error": "Plan capture failed; details withheld."}]
    config = AnonymizationConfig(machine_id_salt="boundary-test-salt")
    path = ResultExporter(output_dir=tmp_path / "run", anonymize=marked).export_result(result, ["json"])["json"]
    companion = path.with_suffix(".plans.json")
    payload = json.loads(companion.read_bytes())
    assert payload["capture_failures"] == 1
    assert payload["errors"] == (expected if marked else result.plan_capture_errors)
    main = json.loads(path.read_bytes())
    assert main["queries"][0]["plan_capture_error"] == payload["errors"][0]["error"]
    main["queries"][0]["plan_capture_error"] = message
    path.write_text(json.dumps(main), encoding="utf-8")
    assert result.plan_capture_errors[0]["error"] == message
    payload["errors"] = [{**scope, "error": message, "detail": message}]
    companion.write_text(json.dumps(payload), encoding="utf-8")
    original = companion.read_bytes()
    assert unanonymized_plans_findings(main) and unanonymized_plans_findings(payload)

    staged, scratch = publish_mod._redacted_publish_source(path)
    try:
        assert staged is not None
        assert _validate_source_bundle_for_publication(staged) == []
        assert json.loads(staged.read_bytes())["queries"][0]["plan_capture_error"] == expected[0]["error"]
        assert json.loads(staged.with_suffix(".plans.json").read_bytes())["errors"] == expected
    finally:
        if scratch:
            scratch.cleanup()
    submission = tmp_path / "submission"
    submission.mkdir()
    submitted, files = _stage_submission_bundle(path, [companion], AnonymizationManager(config), submission)
    assert json.loads(submitted.read_bytes())["queries"][0]["plan_capture_error"] == expected[0]["error"]
    assert json.loads(files[0].read_bytes())["errors"] == expected
    assert companion.read_bytes() == original


def test_tuning_companion_with_path_leak_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _source(tmp_path, {"queries": {}, "errors": {}})
    (source.parent / (source.stem + ".tuning.json")).write_text(
        json.dumps({"notes": "/Users/synthetic-user/tuning.sql"}), encoding="utf-8"
    )
    printed: list[str] = []
    monkeypatch.setattr(publish_mod.console, "print", lambda *a, **_k: printed.append(str(a[0])))
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is None

    assert not target.exists() or list(target.iterdir()) == []
    assert ".tuning.json" in "\n".join(printed)
    assert "synthetic" not in "\n".join(printed)


def test_override_companion_with_path_leak_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _source(tmp_path, {"queries": {}, "errors": {}})
    (source.parent / (source.stem + ".override.json")).write_text(
        json.dumps({"reason": "see /Users/synthetic-user/notes.md"}), encoding="utf-8"
    )
    printed: list[str] = []
    monkeypatch.setattr(publish_mod.console, "print", lambda *a, **_k: printed.append(str(a[0])))
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is None

    assert not target.exists() or list(target.iterdir()) == []
    assert "synthetic" not in "\n".join(printed)


def test_source_directory_path_in_redacted_output_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _source(tmp_path, {"queries": {}, "errors": {}})
    leaked = {"export": {"anonymized": True}, "note": f"{source.parent.resolve()}/run"}
    redacted = tmp_path / "redacted.json"
    redacted.write_text(json.dumps(leaked), encoding="utf-8")
    monkeypatch.setattr(publish_mod.console, "print", lambda *a, **_k: None)

    assert not publish_mod._redacted_output_is_clean(
        redacted, roots=publish_mod._local_roots(source), require_anonymized_marker=True
    )


def _keyed_plans_payload() -> dict:
    variants = [
        {"plan_fingerprint": "a" * 16, "iterations": [0]},
        {"plan_fingerprint": "b" * 16, "iterations": [1]},
    ]
    entry = {
        "plan": {
            "query_id": "Q1",
            "platform": "duckdb",
            "raw_explain_output": LEAK_RAW,
            "logical_root": {"operator_id": "1", "operator_type": "Scan", "table_name": "lineitem"},
            "plan_fingerprint": "a" * 16,
        },
        "plan_fingerprint": "a" * 16,
        "fingerprint_varied": True,
        "fingerprint_variants": variants,
    }
    return {
        "plans_captured": 1,
        "capture_failures": 0,
        "queries": {"Q1#0:power": entry},
    }


def test_stream_keyed_plans_companion_keeps_keys_and_variation_fields(tmp_path: Path) -> None:
    plans = _keyed_plans_payload()
    source = _source(tmp_path, plans, "power")
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None

    published = json.loads((target / (source.stem + ".plans.json")).read_text(encoding="utf-8"))
    assert set(published["queries"]) == {"Q1#0:power"}
    entry = published["queries"]["Q1#0:power"]
    assert entry["fingerprint_varied"] is True
    assert entry["fingerprint_variants"] == plans["queries"]["Q1#0:power"]["fingerprint_variants"]


def test_stream_keyed_plans_companion_is_still_sanitized(tmp_path: Path) -> None:
    source = _source(tmp_path, _keyed_plans_payload(), "power")
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is not None

    text = (target / (source.stem + ".plans.json")).read_text(encoding="utf-8")
    assert "synthetic" not in text
    entry = json.loads(text)["queries"]["Q1#0:power"]
    assert entry["plan"]["raw_explain_output"] is None
    assert find_public_path_leaks(json.loads(text)) == []


def test_stream_keyed_plans_companion_with_unremovable_leak_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path, _keyed_plans_payload(), "power")
    monkeypatch.setattr(publish_mod, "public_plans_payload", lambda payload, roots=(), primary=None: payload)
    target = tmp_path / "published"

    assert publish_bundle(source, target=str(target), label="local", quiet=True) is None
    assert not target.exists() or list(target.iterdir()) == []
