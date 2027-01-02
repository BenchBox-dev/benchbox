from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import benchbox.validation.bundle as bundle_validation
from scripts.vendor_condition_corpus_report import classify_corpus, main, render_report

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write(directory: Path, stem: str, platform: str, run_timestamp: str, manifest_extra: dict | None = None) -> None:
    (directory / f"{stem}.json").write_text(
        json.dumps({"platform": {"name": platform}, "run": {"timestamp": run_timestamp}}), encoding="utf-8"
    )
    manifest = {
        "bundle_file": f"{stem}.json",
        "funding": "unspecified",
        "result_source": "internal",
        **(manifest_extra or {}),
    }
    (directory / f"{stem}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.fixture
def published_old_bq(tmp_path, monkeypatch):
    _write(tmp_path, "old_bq", "BigQuery", "2026-09-19T21:11:34")
    digest = hashlib.sha256((tmp_path / "old_bq.json").read_bytes()).hexdigest()
    monkeypatch.setattr(bundle_validation, "PUBLISHED_BEFORE_VENDOR_RULES", frozenset({digest}))


def _statuses(rows: list[dict[str, str]]) -> dict[str, str]:
    return {row["bundle"]: row["status"] for row in rows}


@pytest.mark.usefixtures("published_old_bq")
def test_classifies_pre_policy_evidence_backed_and_none(tmp_path):
    _write(
        tmp_path,
        "old_sf",
        "Snowflake",
        "2026-09-19T21:11:34",
        {
            "plan_tier": "paid",
            "self_run": True,
            "released_build": True,
            "vendor_notice": {"sent_on": "2026-09-01", "reference": "t"},
        },
    )
    _write(tmp_path, "new_db", "Databricks", "2026-09-19T21:11:34")
    _write(tmp_path, "duck", "DuckDB", "2026-09-19T21:11:34")

    statuses = _statuses(classify_corpus(tmp_path, frozenset()))

    assert statuses == {
        "old_bq.json": "pre_policy",
        "old_sf.json": "evidence_backed",
        "new_db.json": "none",
    }


def test_a_result_in_a_nested_folder_is_checked(tmp_path):
    nested = tmp_path / "tpch" / "bigquery" / "sf1"
    nested.mkdir(parents=True)
    _write(nested, "new_bq", "BigQuery", "2026-12-27T00:00:00", {"plan_tier": "paid"})

    assert _statuses(classify_corpus(tmp_path, frozenset())) == {"new_bq.json": "none"}


def test_a_vendor_whose_terms_are_not_settled_fails(tmp_path):
    _write(tmp_path, "redshift", "Redshift", "2026-12-27T00:00:00", {"plan_tier": "paid", "self_run": True})

    assert _statuses(classify_corpus(tmp_path, frozenset())) == {"redshift.json": "none"}


def test_an_unlisted_release_statement_fails_on_any_platform(tmp_path):
    _write(tmp_path, "duck", "DuckDB", "2026-12-27T00:00:00", {"repeatable_with_benchbox_version": "0.6.1"})

    assert _statuses(classify_corpus(tmp_path, frozenset())) == {"duck.json": "none"}


def test_withdrawn_bundle_is_reported_withdrawn(tmp_path):
    _write(tmp_path, "new_db", "Databricks", "2026-11-18T00:00:00")

    statuses = _statuses(classify_corpus(tmp_path, frozenset({"new_db.json"})))

    assert statuses == {"new_db.json": "withdrawn"}


def test_manifest_without_bundle_is_none(tmp_path):
    (tmp_path / "orphan.manifest.json").write_text(json.dumps({"bundle_file": "orphan.json"}), encoding="utf-8")
    (tmp_path / "ledger.manifest.json").write_text(json.dumps({"bundles": []}), encoding="utf-8")

    statuses = _statuses(classify_corpus(tmp_path, frozenset()))

    assert statuses == {"orphan.json": "none"}


def test_unreadable_or_platformless_bundle_is_none(tmp_path):
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "broken.manifest.json").write_text(json.dumps({"bundle_file": "broken.json"}), encoding="utf-8")
    (tmp_path / "nameless.json").write_text(json.dumps({"run": {"timestamp": "2026-09-19T00:00:00"}}), encoding="utf-8")
    (tmp_path / "nameless.manifest.json").write_text(json.dumps({"bundle_file": "nameless.json"}), encoding="utf-8")

    statuses = _statuses(classify_corpus(tmp_path, frozenset()))

    assert statuses == {"broken.json": "none", "nameless.json": "none"}


def test_fields_present_but_failing_validation_is_none(tmp_path):
    _write(
        tmp_path,
        "free_sf",
        "Snowflake",
        "2026-09-19T21:11:34",
        {"plan_tier": "free", "self_run": True, "vendor_notice": {"sent_on": "2026-09-01", "reference": "t"}},
    )

    statuses = _statuses(classify_corpus(tmp_path, frozenset()))

    assert statuses == {"free_sf.json": "none"}


@pytest.mark.usefixtures("published_old_bq")
def test_report_counts_and_exit_code(tmp_path, capsys):
    assert main(["--bundles-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "manifests: 1" in output
    assert "pre_policy: 1" in output
    assert "none: 0" in output

    _write(tmp_path, "new_db", "Databricks", "2026-11-18T00:00:00")
    assert main(["--bundles-dir", str(tmp_path)]) == 1


@pytest.mark.usefixtures("published_old_bq")
def test_render_report_lists_every_row(tmp_path):
    report = render_report(classify_corpus(tmp_path, frozenset()))

    assert "| BigQuery | 2026-09-19 | - | none | pre_policy | old_bq.json |" in report
