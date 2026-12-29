from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from _project.scripts.explorer_pipeline.pipeline import (
    ExplorerPipeline,
    PrivacyRejectionError,
    _public_bundle_data,
)
from _project.scripts.explorer_pipeline.transformer import _public_companion_bytes
from _project.scripts.explorer_publish import explorer_publish
from benchbox.core.results.anonymization import AnonymizationManager
from tests.unit.scripts.explorer_pipeline.conftest import MINIMAL_BUNDLE

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LEAKING_PATH = "/Users/alice/secret/db"


def _write_bundle(bundles_dir: Path, name: str, *, leaking: bool = False) -> Path:
    bundles_dir.mkdir(parents=True, exist_ok=True)
    payload = json.loads(json.dumps(MINIMAL_BUNDLE))
    if leaking:
        payload["config"] = {LEAKING_PATH: 1.2}
    path = bundles_dir / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_privacy_rejection_in_a_bundle_fails_the_build(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_bundle(data_dir / "bundles", "leaky.json", leaking=True)

    with pytest.raises(PrivacyRejectionError) as excinfo:
        ExplorerPipeline().run(data_dir, tmp_path / "out")

    message = str(excinfo.value)
    assert "privacy check failed" in message
    assert LEAKING_PATH not in message


def test_privacy_rejection_error_escapes_the_per_bundle_handler() -> None:
    assert not issubclass(PrivacyRejectionError, ValueError)
    assert not issubclass(PrivacyRejectionError, (json.JSONDecodeError, KeyError, TypeError))


def test_explorer_withholds_plan_diagnostics_in_both_public_files(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    bundle = _write_bundle(data_dir / "bundles", "clean.json")
    primary = json.loads(bundle.read_bytes())
    primary["queries"] = [{"id": "Q1", "plan_capture_error": "synthetic-column", "ms": 1, "status": "SUCCESS"}]
    bundle.write_text(json.dumps(primary), encoding="utf-8")
    plans = {"queries": {}, "errors": [{"query_id": "Q1", "error": "synthetic-column", "reason": "parse_error"}]}
    bundle.with_suffix(".plans.json").write_text(json.dumps(plans), encoding="utf-8")

    manager = AnonymizationManager.for_public_only_bundles()
    public, _ = _public_bundle_data(bundle, primary, manager)
    exported = _public_companion_bytes(bundle, ".plans.json", manager, public)
    assert exported is not None
    (error,) = json.loads(exported)["errors"]
    assert error == {"query_id": "Q1", "reason": "parse_error", "error": "Plan capture failed; details withheld."}
    assert public["queries"][0]["plan_capture_error"] == error["error"]

    plans = {"plans": {"errors": {"Q1": "private", "synthetic-private-column": "failure"}}}
    bundle.with_suffix(".plans.json").write_text(json.dumps(plans), encoding="utf-8")
    exported = _public_companion_bytes(bundle, ".plans.json", manager, public)
    assert exported is not None
    assert json.loads(exported)["plans"]["errors"] == [
        {"query_id": "Q1", "error": error["error"]},
        {"error": error["error"]},
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"query_plan": {"raw_explain_output": "synthetic"}},
        {"query_plan_raw": "synthetic"},
        {"metadata": [{"Plan_Capture_Error": "synthetic"}]},
        {"metadata": {"plan_capture_reason": "synthetic"}},
    ],
)
def test_explorer_rejects_private_plans_nested_in_primary_rows(tmp_path: Path, extra) -> None:
    bundle = _write_bundle(tmp_path, "clean.json")
    primary = json.loads(bundle.read_bytes())
    primary["queries"][0].update(extra)
    with pytest.raises(PrivacyRejectionError, match="diagnostic check"):
        _public_bundle_data(bundle, primary, AnonymizationManager.for_public_only_bundles())


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize(
    "entry",
    [
        {"plan": {"raw_explain_output": "private synthetic diagnostic"}},
        {"plan": {"query_id": "Authorization: Bearer synthetic", "logical_root": {"operator_type": "Scan"}}},
        {"plan": {"query_id": "Q6", "logical_root": {"operator_type": "Scan"}}},
        {"plan": {"logical_root": {"properties": {"query_plan_raw": "private synthetic diagnostic"}}}},
        {"plan": {"logical_root": {"children": [{"properties": {"plan_text": "private synthetic SQL"}}]}}},
        {"plan": {"logical_root": {"properties": {"plan_data": {"raw": "private synthetic SQL"}}}}},
        "private synthetic diagnostic",
        ["private synthetic diagnostic"],
        {"plan": ["private synthetic diagnostic"]},
        {"error": "private synthetic diagnostic"},
        {"Plan_Capture_Error": "private synthetic diagnostic"},
        {"plan": {"logical_root": {"properties": {"plan_capture_error": "private synthetic diagnostic"}}}},
        {"plan": {"logical_root": {"properties": {"plan_capture_reason": "private synthetic diagnostic"}}}},
        {"plan": {"error": "private synthetic diagnostic"}},
        {"plan": {"logical_root": {"physical_operator": {"error": "private synthetic diagnostic"}}}},
        {"plan": {"logical_root": {"properties": {"steps": [{"Error": "private synthetic diagnostic"}]}}}},
        {"plan": {"logical_root": {"physical_operator": {"properties": {"error_message": "private"}}}}},
        {"raw_explain_output": "private synthetic diagnostic", "plan": {"logical_root": {"operator_type": "Scan"}}},
        {"plan": {"logical_root": {"children": ["private synthetic diagnostic"]}}},
    ],
)
def test_explorer_rejects_residual_plan_diagnostics(tmp_path: Path, inline: bool, entry) -> None:
    data_dir = tmp_path / "data"
    bundle = _write_bundle(data_dir / "bundles", "clean.json")
    plans = {"queries": {"Q1": entry}}
    if inline:
        bundle.write_text(json.dumps(json.loads(bundle.read_bytes()) | {"plans": plans}), encoding="utf-8")
    else:
        bundle.with_suffix(".plans.json").write_text(json.dumps(plans), encoding="utf-8")
    with pytest.raises(PrivacyRejectionError, match="diagnostic check") as caught:
        ExplorerPipeline().run(data_dir, tmp_path / "out")
    assert "private synthetic" not in str(caught.value)


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize(
    "plans",
    [
        {"queries": {"Authorization: Bearer private synthetic": {"plan": {"logical_root": {}}}}},
        {"queries": {"Q1#0:power:private": {"plan": {"logical_root": {}}}}},
        {"queries": {"unmatched": {"plan": {"logical_root": {}}}}},
        {"queries": "private synthetic diagnostic"},
        {"queries": {}, "Error": "private synthetic diagnostic"},
        {"plans": {"plans": {"errors": {"Q1": "private synthetic diagnostic"}}}},
        {"queries": {}, "Errors": {"private_column": "private synthetic diagnostic"}},
    ],
)
def test_explorer_rejects_unsafe_plan_envelopes(tmp_path: Path, inline: bool, plans) -> None:
    data_dir = tmp_path / "data"
    bundle = _write_bundle(data_dir / "bundles", "clean.json")
    if inline:
        bundle.write_text(json.dumps(json.loads(bundle.read_bytes()) | {"plans": plans}), encoding="utf-8")
    else:
        bundle.with_suffix(".plans.json").write_text(json.dumps(plans), encoding="utf-8")
    with pytest.raises(PrivacyRejectionError, match="diagnostic check") as caught:
        ExplorerPipeline().run(data_dir, tmp_path / "out")
    assert "private synthetic" not in str(caught.value)


def test_explorer_and_seed_keep_verified_error_keys_even_when_metadata_would_drop_them(tmp_path: Path) -> None:
    from scripts.stage_seed_corpus_bundle import _anonymized_companion

    bundle = _write_bundle(tmp_path, "clean.json")
    primary = {"queries": [{"id": "Q1"}, {"id": "path"}]}
    errors = {"Q1": "private", "path": "private", "machine_id": "private"}
    plans = {
        "plans": {"errors": errors},
        "errors": [{"query_id": "synthetic-private-column", "error": "private", "reason": "timeout"}],
    }
    companion = bundle.with_suffix(".plans.json")
    companion.write_text(json.dumps(plans), encoding="utf-8")
    manager = AnonymizationManager.for_public_only_bundles()
    exported = _public_companion_bytes(bundle, ".plans.json", manager, primary)
    assert exported is not None
    public = json.loads(exported)
    assert public == _anonymized_companion(companion, manager, primary)
    assert [item.get("query_id") for item in public["plans"]["errors"]] == ["Q1", "path", None]
    assert public["errors"] == [{"error": "Plan capture failed; details withheld.", "reason": "timeout"}]


def test_privacy_rejection_in_a_plans_companion_fails_the_build(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    bundle = _write_bundle(data_dir / "bundles", "clean.json")
    bundle.with_name("clean.plans.json").write_text(
        json.dumps({"per_path_timings": {LEAKING_PATH: 1.2}}),
        encoding="utf-8",
    )

    with pytest.raises(PrivacyRejectionError) as excinfo:
        ExplorerPipeline().run(data_dir, tmp_path / "out")

    assert "plans privacy check failed" in str(excinfo.value)


def test_privacy_rejection_in_an_applied_receipt_fails_the_build(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    bundle = _write_bundle(data_dir / "bundles", "clean.json")
    bundle.with_name("clean.applied.json").write_text(
        json.dumps({"receipt": {"per_path_timings": {LEAKING_PATH: 1.2}}}),
        encoding="utf-8",
    )

    with pytest.raises(PrivacyRejectionError) as excinfo:
        ExplorerPipeline().run(data_dir, tmp_path / "out")

    assert "applied receipt privacy check failed" in str(excinfo.value)


def test_privacy_rejection_leaves_a_clean_corpus_publishing(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_bundle(data_dir / "bundles", "first.json")

    output = tmp_path / "out"
    ExplorerPipeline().run(data_dir, output)

    assert list((output / "bundles").glob("*.json")), "clean corpus published nothing"


def test_privacy_rejection_still_tolerates_a_malformed_companion(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    bundle = _write_bundle(data_dir / "bundles", "clean.json")
    bundle.with_name("clean.plans.json").write_text("{not json", encoding="utf-8")

    output = tmp_path / "out"
    ExplorerPipeline().run(data_dir, output)

    assert list((output / "bundles").glob("*.json")), "a malformed companion should not stop publication"


def test_privacy_rejection_makes_the_publish_command_exit_non_zero(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_bundle(data_dir / "bundles", "leaky.json", leaking=True)

    result = CliRunner().invoke(
        explorer_publish,
        ["build", "--data-dir", str(data_dir), "--output", str(tmp_path / "out")],
    )

    assert result.exit_code != 0, "a leaking bundle produced a successful publish"
    normalized_output = " ".join(result.output.split())
    assert "privacy check failed" in normalized_output
    assert LEAKING_PATH not in result.output
