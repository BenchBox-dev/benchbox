from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from benchbox.core.results import exporter as exporter_module
from benchbox.core.results.anonymization import anonymize_plans_payload, find_public_path_leaks
from benchbox.core.results.exporter import ResultExporter, ResultExportError
from benchbox.validation.bundle import unanonymized_plans_findings
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

HOME = "/Users/synthetic-user"
OUT_DIR = "/srv/synthetic-out/results"
DATA_DIR = "/srv/synthetic-data/tpch_sf001"
FINGERPRINT = "f" * 64


def _text_plan() -> str:
    return f"Parquet SCAN [{HOME}/data/lineitem.parquet]\nParquet SCAN [{DATA_DIR}/orders.parquet]\n  PROJECT 2/16"


def _payload() -> dict:
    text = _text_plan()
    return {
        "version": "2.1",
        "run_id": "run-1",
        "plans_captured": 3,
        "queries": {
            "Q1": {
                "fingerprint": FINGERPRINT,
                "fingerprint_varied": True,
                "fingerprint_variants": [{"fingerprint": FINGERPRINT, "iteration": 1}],
                "plan_format": "text",
                "plan_text": text,
                "plan": {
                    "platform": "polars",
                    "plan_type": "optimized",
                    "plan_text": text,
                    "plan_data": {"optimized_plan": text, "logical_plan": f"FROM {OUT_DIR}/x.csv"},
                    "optimization_hints": [f"hint {HOME}/a"],
                    "raw_explain_output": text,
                },
            },
            "Q2": {"plan_format": "text", "plan": f"SCAN {HOME}/legacy.parquet"},
        },
        "errors": [{"query_id": "Q3", "error": "boom"}],
    }


def test_anonymize_plans_payload_sanitizes_text_fields_on_a_copy():
    payload = _payload()
    before = copy.deepcopy(payload)

    sanitized = anonymize_plans_payload(payload, roots=[OUT_DIR, DATA_DIR], primary={"queries": [{"id": "Q3"}]})

    assert payload == before
    assert find_public_path_leaks(sanitized, roots=[OUT_DIR, DATA_DIR, HOME]) == []
    q1 = sanitized["queries"]["Q1"]
    assert q1["fingerprint"] == FINGERPRINT
    assert q1["fingerprint_varied"] is True
    assert q1["fingerprint_variants"] == before["queries"]["Q1"]["fingerprint_variants"]
    assert q1["plan"]["plan_text"] == q1["plan_text"]
    assert "<redacted>" in q1["plan"]["plan_data"]["logical_plan"]
    assert "PROJECT 2/16" in q1["plan"]["plan_text"]
    assert list(q1["plan"]["plan_data"]) == ["optimized_plan", "logical_plan"]
    assert sanitized["queries"]["Q2"]["plan"] == "SCAN <redacted>"
    assert sanitized["errors"] == [{"query_id": "Q3", "error": "Plan capture failed; details withheld."}]


def test_anonymize_plans_payload_leaves_clean_plan_text_unchanged():
    clean = "Seq Scan on public.lineitem\n  Filter: (l_shipdate < '1998-01-01')\nSCAN catalog.db.orders https://example.com/a"
    payload = {
        "queries": {"Q1": {"plan_text": clean, "plan": {"plan_text": clean, "plan_data": {"logical_plan": clean}}}}
    }

    assert anonymize_plans_payload(payload) == payload


def test_export_anonymize_text_companion_has_no_leaks(monkeypatch, tmp_path):
    monkeypatch.setattr(exporter_module, "build_plans_payload", lambda _result: _payload())
    result = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform="polars-df",
        execution_id="r",
        duration_seconds=1.0,
        total_queries=1,
        successful_queries=1,
        query_plans_captured=1,
        platform_info={"working_dir": DATA_DIR},
    )

    exported = ResultExporter(output_dir=tmp_path, anonymize=True).export_result(result, formats=["json"])
    text = (tmp_path / f"{exported['json'].stem}.plans.json").read_text(encoding="utf-8")

    assert find_public_path_leaks(json.loads(text), roots=[DATA_DIR, tmp_path]) == []
    assert HOME not in text
    assert DATA_DIR not in text
    assert Path(tmp_path).as_posix() not in text


def test_public_plan_errors_keep_verified_legacy_and_normalized_selectors():
    from benchbox.core.results.anonymization import anonymize_plans_payload
    from benchbox.validation.bundle import PUBLIC_PLAN_ERROR, unanonymized_plans_findings

    for row, query_id in (
        ({"query_id": "Q1"}, "1"),
        ({"id": "14a"}, "Q14A"),
        ({"id": "Q14A"}, "14a"),
        ({"id": 0}, "Q0"),
        ({"id": "1_v1"}, "Q1v1"),
        ({"id": "Q1v1"}, "1_v1"),
        ({"id": "22_v10"}, "Q22v10"),
        ({"id": "Q22v10"}, "22_v10"),
    ):
        primary = {"queries": [row]}
        details = {"query_id": query_id, "run_type": "measurement", "error": "unknown private_column"}
        plans = {
            "queries": {query_id: {"plan_capture_error": "private", "plan_capture_reason": "private_column"}},
            "errors": [details],
            "plans": {"errors": {query_id: "private"}},
        }
        assert unanonymized_plans_findings(plans, primary=primary), row
        public = anonymize_plans_payload(plans, primary=primary)
        assert public["errors"] == [details | {"error": PUBLIC_PLAN_ERROR}], row
        assert public["plans"]["errors"] == {query_id: PUBLIC_PLAN_ERROR}, row
        assert public["queries"][query_id] == {"plan_capture_error": PUBLIC_PLAN_ERROR}, row
        assert not unanonymized_plans_findings(public, primary=primary), row


def _result_with_plan(query_id, properties):
    plan = {
        "query_id": query_id,
        "platform": "duckdb",
        "logical_root": {"operator_id": "1", "operator_type": "Scan", "properties": properties},
    }
    return make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform="duckdb",
        execution_id="r",
        duration_seconds=1.0,
        total_queries=1,
        successful_queries=1,
        query_plans_captured=1,
        query_results=[{"query_id": "Q1", "execution_time": 1.0, "status": "SUCCESS", "query_plan": plan}],
    )


def test_structured_export_withholds_a_plan_holding_a_credential(tmp_path):
    result = _result_with_plan("Authorization: Bearer synthetic", {})
    ResultExporter(output_dir=tmp_path, anonymize=True).export_result(result, formats=["json"])
    written = {path.name: path.read_text(encoding="utf-8") for path in tmp_path.glob("*.json")}
    assert not any("synthetic" in text for text in written.values())
    (plans,) = (json.loads(text) for name, text in written.items() if name.endswith(".plans.json"))
    assert not plans["queries"]
    assert [error["reason"] for error in plans["errors"]] == ["credential_withheld"]


@pytest.mark.parametrize(
    ("query_id", "properties"),
    [
        ("Q1", {"error_message": "synthetic private error"}),
        ("Q1", {"plan_data": "synthetic private SQL"}),
        ("Q2", {}),
    ],
)
def test_structured_export_rejects_residual_diagnostics_before_writing(tmp_path, query_id, properties):
    result = _result_with_plan(query_id, properties)
    with pytest.raises(ResultExportError, match="public plan diagnostic check") as caught:
        ResultExporter(output_dir=tmp_path, anonymize=True).export_result(result, formats=["json"])
    assert "synthetic" not in str(caught.value)
    assert not list(tmp_path.glob("*.json"))


def test_public_export_withholds_raw_text_and_sanitizes_errors(monkeypatch, tmp_path):
    payload = _payload()
    payload["capture_failures"] = 1
    payload["queries"]["Q1"].update(stream=2, iteration=3)
    payload["queries"]["Q1#2:power:2"] = payload["queries"].pop("Q1")
    payload["errors"] = [
        {
            "query_id": "Q3",
            "error": "open postgresql://u:pw@h/db token=abc Bearer abcdefgh12345678 token=Bearer 10.0.0.1-tailsecret",
        }
    ]
    monkeypatch.setattr(exporter_module, "build_plans_payload", lambda _result: payload)
    result = make_benchmark_results(
        benchmark_id="tpch",
        platform="polars-df",
        query_plans_captured=2,
        query_results=[{"query_id": f"Q{i}", "status": "SUCCESS", "execution_time": 1.0} for i in range(1, 4)],
    )

    public = ResultExporter(output_dir=tmp_path / "public", anonymize=True).export_result(result, formats=["json"])
    text = public["json"].with_suffix(".plans.json").read_text(encoding="utf-8")
    companion = json.loads(text)
    local = ResultExporter(output_dir=tmp_path / "local", anonymize=False).export_result(result, formats=["json"])

    assert companion["queries"] == {}
    assert (companion["plans_captured"], companion["capture_failures"]) == (0, 3)
    assert companion["errors"][2] == {
        "query_id": "Q1",
        "error": "Plan capture failed; details withheld.",
        "reason": "raw_plan_withheld",
        "stream_id": 2,
        "iteration": 3,
        "test_type": "power",
        "run": 2,
    }
    for secret in ("u:pw", "token=abc", "abcdefgh12345678", "tailsecret", "PROJECT 2/16", "legacy.parquet"):
        assert secret not in text
    assert unanonymized_plans_findings(companion, primary=json.loads(public["json"].read_bytes())) == []
    assert "PROJECT 2/16" in local["json"].with_suffix(".plans.json").read_text(encoding="utf-8")


CUSTOM_HOME = "/srv/synthetic-home-xyz"


def test_anonymize_plans_payload_redacts_top_level_errors(monkeypatch):
    monkeypatch.setenv("HOME", CUSTOM_HOME)
    monkeypatch.setenv("USERPROFILE", CUSTOM_HOME)
    payload = {
        "queries": {},
        "errors": [
            {"query_id": "Q3", "error": f"cannot open {CUSTOM_HOME}/data/part.tbl", "detail": ["x", 3, None]},
            "plain",
            7,
        ],
    }
    payload["queries"] = {"Q1": {"plan": "SCAN x"}}

    primary = {"queries": [{"id": "Q3"}]}
    sanitized = anonymize_plans_payload(payload, primary=primary)

    assert find_public_path_leaks(sanitized) == []
    assert CUSTOM_HOME not in str(sanitized["errors"])
    assert sanitized["errors"][0] == {"query_id": "Q3", "error": "Plan capture failed; details withheld."}
    assert sanitized["errors"][1:] == ["Plan capture failed; details withheld."] * 2
    assert anonymize_plans_payload(sanitized, primary=primary) == sanitized


def test_anonymize_plans_payload_redacts_errors_mapping_and_string(monkeypatch):
    monkeypatch.setenv("HOME", CUSTOM_HOME)
    monkeypatch.setenv("USERPROFILE", CUSTOM_HOME)
    mapping = anonymize_plans_payload({"queries": {}, "errors": {"Q3": f"open {CUSTOM_HOME}/a"}})
    text = anonymize_plans_payload({"queries": {}, "errors": f"open {CUSTOM_HOME}/a"})

    assert CUSTOM_HOME not in str(mapping["errors"]) + str(text["errors"])
    assert anonymize_plans_payload({"queries": {}, "errors": None})["errors"] is None
    assert anonymize_plans_payload({"queries": {}, "errors": 5})["errors"] == 5
