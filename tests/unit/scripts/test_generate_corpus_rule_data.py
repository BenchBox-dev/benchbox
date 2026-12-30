from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import generate_corpus_rule_data as script
import pytest

from benchbox.core.tpcdi import result_block

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def committed_audit_receipts(monkeypatch: pytest.MonkeyPatch) -> None:
    committed = json.loads(script.DATA_PATH.read_text(encoding="utf-8"))
    receipts = committed["tpcdi_audit"]["accepted_audit_receipts"]
    monkeypatch.setattr(script, "audit_statements", lambda p: (f"{p.platform}:{p.execution_mode}",))
    monkeypatch.setattr(script, "receipt_sha256", lambda statements, profile: receipts[statements[0]][-1]["sql_sha256"])


def test_committed_data_file_matches_the_scale_registry_and_tpc_spec() -> None:
    assert script.drift() is None


@pytest.mark.usefixtures("committed_audit_receipts")
def test_committed_audit_receipts_alone_report_no_drift() -> None:
    assert script.drift() is None


@pytest.mark.usefixtures("committed_audit_receipts")
def test_etl_sql_drift_requires_regenerating_the_portable_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    etl = shutil.copytree(result_block.ETL_DIR, tmp_path / "etl")
    sql = next(etl.rglob("*.sql"))
    sql.write_bytes(sql.read_bytes() + b"\n")
    monkeypatch.setattr(result_block, "ETL_DIR", etl)

    assert script.REGENERATE_COMMAND in (script.drift() or "")


@pytest.mark.usefixtures("committed_audit_receipts")
def test_a_changed_data_file_fails_with_the_regenerate_command(tmp_path) -> None:
    stale = tmp_path / "corpus_rule_data.json"
    stale.write_text(script.DATA_PATH.read_text(encoding="utf-8").replace('"tpch": {', '"tpch": {"7.0": 9,', 1))

    problem = script.drift(stale)

    assert problem is not None
    assert script.REGENERATE_COMMAND in problem


@pytest.mark.parametrize(
    "difference",
    [
        {"dialect": "other"},
        {"appendix_modifications": ("other",)},
        {"reporting_modifications": ("other",)},
        {"visibility_modifications": ("other",)},
        {"validation_rewrites": (("other", {"scale": 2}),)},
        {"split_audit": True},
    ],
    ids=lambda difference: next(iter(difference)),
)
def test_profiles_that_render_differently_never_share_a_receipt(
    difference: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = dataclasses.replace(script.tpcdi_profiles()["duckdb", "sql"], split_audit=False)
    profiles = {("duckdb", "sql"): base, ("other", "sql"): dataclasses.replace(base, platform="other", **difference)}
    monkeypatch.setattr(script, "admitted_keys", lambda: tuple(profiles))
    monkeypatch.setattr(script, "tpcdi_profiles", lambda: profiles)
    monkeypatch.setattr(script, "audit_statements", lambda profile: ())
    monkeypatch.setattr(script, "receipt_sha256", lambda statements, profile: profile.platform)

    assert script._audit_receipts(None)["other:sql"][-1]["sql_sha256"] == "other"


def test_regeneration_appends_a_changed_render_and_keeps_every_earlier_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = json.loads(script.DATA_PATH.read_text(encoding="utf-8"))
    receipts = committed["tpcdi_audit"]["accepted_audit_receipts"]
    receipts["datafusion:sql"].insert(0, {"sql_sha256": "0" * 64, "modifications": []})
    previous = tmp_path / "corpus_rule_data.json"
    previous.write_text(script.render(committed), encoding="utf-8")
    monkeypatch.setattr(script, "audit_statements", lambda profile: ())
    monkeypatch.setattr(script, "receipt_sha256", lambda statements, profile: "f" * 64)

    regenerated = script.build_data(previous)["tpcdi_audit"]["accepted_audit_receipts"]

    for key in ("datafusion:sql", "duckdb:sql"):
        *earlier, added = regenerated[key]
        assert earlier == receipts[key]
        assert added["sql_sha256"] == "f" * 64


def test_a_missing_data_file_fails(tmp_path) -> None:
    assert "does not exist" in (script.drift(tmp_path / "absent.json") or "")


@pytest.mark.usefixtures("committed_audit_receipts")
def test_a_changed_stream_minimum_in_the_source_changes_the_data(monkeypatch) -> None:
    monkeypatch.setattr(script, "min_streams_for_scale", lambda benchmark, scale: 99)

    assert script.drift() is not None


def test_reference_scales_in_the_data_file_follow_the_shared_loader() -> None:
    from benchbox.core.expected_results import has_row_count_reference
    from benchbox.core.results import corpus_rule

    recorded = corpus_rule.load_data()["row_count_reference_scales"]
    assert recorded == script.row_count_reference_scales()
    for benchmark in ("tpch", "tpcds", "ssb"):
        for scale in (0.01, 0.1, 0.5, 1.0, 3.0, 10.0, 100.0):
            assert corpus_rule.row_count_reference_exists(benchmark, scale) == has_row_count_reference(benchmark, scale)
    assert not corpus_rule.row_count_reference_exists("amplab", 1.0)
    assert not corpus_rule.row_count_reference_exists(None, 1.0)


@pytest.mark.usefixtures("committed_audit_receipts")
def test_a_changed_reference_source_changes_the_data(monkeypatch) -> None:
    monkeypatch.setattr(script, "has_row_count_reference", lambda benchmark, scale: False)

    assert script.drift() is not None


@pytest.mark.usefixtures("committed_audit_receipts")
def test_a_scale_added_to_the_registry_but_not_the_data_file_fails_the_check(monkeypatch) -> None:
    real_rule = script.get_scale_factor_rule

    def widened(benchmark_id: str):
        rule = real_rule(benchmark_id)
        if benchmark_id != "tpch":
            return rule
        return dataclasses.replace(rule, standard=(*rule.standard, 3000.0))

    monkeypatch.setattr(script, "get_scale_factor_rule", widened)

    problem = script.drift()

    assert problem is not None
    assert script.REGENERATE_COMMAND in problem
    assert script.main(["--check"]) != 0


@pytest.mark.usefixtures("committed_audit_receipts")
def test_a_changed_minimum_throughput_stream_count_changes_the_data(monkeypatch) -> None:
    monkeypatch.setattr(script, "MIN_THROUGHPUT_STREAMS", 7)

    assert script.drift() is not None


def test_the_rule_module_reads_the_minimum_throughput_streams_from_the_data_file() -> None:
    from benchbox.core.results import corpus_rule
    from benchbox.core.schemas import MIN_THROUGHPUT_STREAMS

    assert corpus_rule.min_throughput_streams() == MIN_THROUGHPUT_STREAMS
