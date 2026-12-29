from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from _project.scripts.results_explorer_corpus_migrate import _semantic_signature, migrate
from benchbox.core.results.anonymization import MissingPublicPseudonymSaltError, public_pseudonym_salt_path
from benchbox.core.results.canonical_json import canonical_json_bytes

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _pseudonym_salt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENCHBOX_MACHINE_ID_SALT", "test-salt")


def test_migrate_refuses_without_salt_and_creates_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BENCHBOX_MACHINE_ID_SALT", raising=False)
    with pytest.raises(MissingPublicPseudonymSaltError) as raised:
        migrate(bundles_dir=tmp_path, write=False, manifest_path=tmp_path / "migration.json")
    assert str(public_pseudonym_salt_path()) in str(raised.value)
    assert not public_pseudonym_salt_path().exists()
    assert not public_pseudonym_salt_path().parent.exists()


def test_migrate_uses_the_existing_salt_file_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("BENCHBOX_MACHINE_ID_SALT", raising=False)
    salt_path = public_pseudonym_salt_path()
    salt_path.parent.mkdir(parents=True)
    salt_path.write_text("file-salt", encoding="utf-8")
    _write_fixture(tmp_path)

    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.json")

    migrated = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert "/Users/" not in json.dumps(migrated)
    assert salt_path.read_text(encoding="utf-8") == "file-salt"
    assert str(salt_path) in capsys.readouterr().err


def test_migrate_env_wins_over_the_salt_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    salt_path = public_pseudonym_salt_path()
    salt_path.parent.mkdir(parents=True)
    salt_path.write_text("file-salt", encoding="utf-8")
    env_dir, file_dir = tmp_path / "env", tmp_path / "file"
    env_dir.mkdir()
    file_dir.mkdir()
    _write_fixture(env_dir)
    _write_fixture(file_dir)

    migrate(bundles_dir=env_dir, write=True, manifest_path=env_dir / "migration.json")
    monkeypatch.delenv("BENCHBOX_MACHINE_ID_SALT")
    migrate(bundles_dir=file_dir, write=True, manifest_path=file_dir / "migration.json")

    env_companion = (env_dir / "run.tuning.json").read_text(encoding="utf-8")
    file_companion = (file_dir / "run.tuning.json").read_text(encoding="utf-8")
    assert "/Users/" not in env_companion + file_companion
    assert env_companion != file_companion


def _bundle() -> dict[str, object]:
    return {
        "version": "2.0",
        "benchmark": {"id": "tpch", "scale_factor": 0.01, "test_type": "power", "name": "TPC-H"},
        "platform": {"name": "DuckDB", "version": "1.2.3"},
        "run": {"id": "run-1", "timestamp": "2026-05-01T12:00:00Z", "total_duration_ms": 42},
        "summary": {"validation": "passed", "queries": 1, "tpc_metrics": {"power_at_size": 2.5}},
        "queries": [{"id": "q1", "ms": 42, "status": "SUCCESS", "run_type": "measurement"}],
        "metadata": {"working_dir": "/Users/alice/private/benchbox"},
    }


def _write_fixture(root: Path) -> tuple[Path, Path, Path]:
    bundle = root / "run.json"
    companion = root / "run.tuning.json"
    manifest = root / "run.manifest.json"
    bundle.write_text(json.dumps(_bundle()), encoding="utf-8")
    companion.write_text(
        json.dumps({"source_file": "/Users/alice/private/tuning.json", "requested": {}}), encoding="utf-8"
    )
    manifest.write_text(
        json.dumps(
            {
                "bundle_file": bundle.name,
                "bundle_hash": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                "companion_hashes": {companion.name: hashlib.sha256(companion.read_bytes()).hexdigest()},
                "submitted_by": "/Users/alice/private/operator",
            }
        ),
        encoding="utf-8",
    )
    return bundle, companion, manifest


def test_dry_run_reports_mapping_without_writing(tmp_path: Path) -> None:
    bundle, companion, manifest = _write_fixture(tmp_path)
    before = {path: path.read_bytes() for path in (bundle, companion, manifest)}

    result = migrate(bundles_dir=tmp_path, write=False, manifest_path=tmp_path / "migration.json")

    assert result["summary"] == {
        "total_bundles": 1,
        "changed_bundles": 1,
        "unchanged_bundles": 0,
        "result_id_changes": 1,
        "companion_changes": 1,
        "manifest_changes": 1,
    }
    assert {path: path.read_bytes() for path in before} == before
    assert not (tmp_path / "migration.json").exists()


def _bind_source(bundle: Path, manifest: Path, *companions: Path) -> None:
    data = json.loads(manifest.read_bytes())
    data["bundle_hash"] = hashlib.sha256(bundle.read_bytes()).hexdigest()
    for path in companions:
        data["companion_hashes"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_bytes(canonical_json_bytes(data))


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("source", ["primary", "plans", "tuning", "missing"])
def test_privacy_migration_never_certifies_changed_source_bytes(tmp_path: Path, source: str, write: bool) -> None:
    bundle, tuning, manifest = _write_fixture(tmp_path)
    plans = bundle.with_suffix(".plans.json")
    plans.write_bytes(canonical_json_bytes({"queries": {}, "run_id": "run-1"}))
    _bind_source(bundle, manifest, plans)
    if source == "missing":
        plans.unlink()
    else:
        path = {"primary": bundle, "plans": plans, "tuning": tuning}[source]
        path.write_bytes(path.read_bytes() + b" ")
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="source .* hash mismatch"):
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("remaining", ["manifest", "companion", "both"])
def test_missing_primary_blocks_every_bundle_before_writes(tmp_path: Path, remaining: str, write: bool) -> None:
    _write_fixture(tmp_path)
    orphan = tmp_path / "orphan"
    orphan.mkdir()
    bundle, tuning, manifest = _write_fixture(orphan)
    plans = bundle.with_suffix(".plans.json")
    plans.write_bytes(canonical_json_bytes({"errors": {"q1": "private"}}))
    _bind_source(bundle, manifest, plans)
    bundle.unlink()
    tuning.unlink()
    if remaining == "manifest":
        plans.unlink()
    if remaining == "companion":
        manifest.unlink()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    with pytest.raises(ValueError, match="existing primary"):
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert {path: path.read_bytes() for path in tmp_path.rglob("*.json")} == before


def test_write_preserves_semantics_and_updates_manifest_hashes(tmp_path: Path) -> None:
    bundle, companion, manifest = _write_fixture(tmp_path)
    original = json.loads(bundle.read_text(encoding="utf-8"))

    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.json")

    public_bundle = json.loads(bundle.read_text(encoding="utf-8"))
    public_companion = json.loads(companion.read_text(encoding="utf-8"))
    public_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    assert _semantic_signature(original) == _semantic_signature(public_bundle)
    assert "/Users/" not in json.dumps(public_bundle)
    assert "/Users/" not in json.dumps(public_companion)
    assert "/Users/" not in json.dumps(public_manifest)
    assert public_manifest["bundle_hash"] == hashlib.sha256(bundle.read_bytes()).hexdigest()
    assert public_manifest["companion_hashes"][companion.name] == hashlib.sha256(companion.read_bytes()).hexdigest()


def test_migration_withholds_plan_diagnostics_even_on_marked_bundles(tmp_path: Path) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    plans = bundle.with_suffix(".plans.json")
    audit = tmp_path / "migration.manifest.json"
    message = "private engine diagnostic: synthetic-column"
    scope = {
        "query_id": "q1",
        "iteration": 2,
        "stream_id": 1,
        "run": 2,
        "test_type": "throughput",
        "reason": "parse_error",
    }
    primary = json.loads(bundle.read_bytes())
    primary["export"] = {"anonymized": True}
    primary["benchmark"]["test_type"] = "throughput"
    primary["queries"][0].update(
        plan_capture_error=message, plan_capture_reason="parse_error", iter=2, stream=1, test_type="throughput", run=2
    )
    bundle.write_bytes(canonical_json_bytes(primary))
    errors = [{**scope, "error": message, "detail": message}]
    plans.write_bytes(canonical_json_bytes({"queries": {}, "capture_failures": 1, "errors": errors}))
    _bind_source(bundle, manifest, plans)

    before = {path: path.read_bytes() for path in tmp_path.iterdir()}
    preview = migrate(bundles_dir=tmp_path, write=False, manifest_path=audit)
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before
    changes = {change["file"]: change["new_sha256"] for change in preview["bundles"][0]["companion_changes"]}

    migrate(bundles_dir=tmp_path, write=True, manifest_path=audit)
    row = json.loads(bundle.read_bytes())["queries"][0]
    public = json.loads(plans.read_bytes())
    assert row["plan_capture_error"] == "Plan capture failed; details withheld."
    assert row["plan_capture_reason"] == scope["reason"]
    assert (row["test_type"], row["run"], row["stream"], row["iter"]) == ("throughput", 2, 1, 2)
    assert public["errors"] == [{**scope, "error": row["plan_capture_error"]}]
    assert public["capture_failures"] == 1
    digest = hashlib.sha256(plans.read_bytes()).hexdigest()
    assert changes[plans.name] == digest == json.loads(manifest.read_bytes())["companion_hashes"][plans.name]
    after = {path: path.read_bytes() for path in tmp_path.iterdir()}
    assert all(message.encode() not in data for data in after.values())
    migrate(bundles_dir=tmp_path, write=True, manifest_path=audit)
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == after


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"errors": {"/Users/synthetic-user/private/data.csv": "failure"}}, "unsafe query ID"),
        ({"errors": {"Authorization: Bearer synthetic-example": "failure"}}, "unsafe query ID"),
        ({"errors": {"synthetic-private-column": "failure"}}, "unsafe query ID"),
        ({"plans": {"errors": {"synthetic-private-column": "failure"}}}, "unsafe query ID"),
        ({"errors": {"192.0.2.1": "failure"}}, "unsafe query ID"),
        ({"queries": {"Authorization: Bearer synthetic-example": {"plan": {}}}}, "public diagnostic check"),
        ({"queries": {"q2": {"plan": {}}}}, "public diagnostic check"),
        ({"queries": {"q1#0:power:synthetic": {"plan": {}}}}, "public diagnostic check"),
        ({"queries": {}, "plans_captured": 1}, "inconsistent captured plan count"),
        ({"queries": {"q1": {"plan": {"raw_explain_output": "synthetic diagnostic"}}}}, "public diagnostic check"),
        ({"queries": {"q1": "private diagnostic"}}, "public diagnostic check"),
        ({"queries": {"q1": ["private diagnostic"]}}, "public diagnostic check"),
        ({"queries": "private diagnostic"}, "public diagnostic check"),
        ({"queries": {"q1": {"error": "private diagnostic"}}}, "public diagnostic check"),
        ({"queries": {"q1": {"raw_explain_output": "private diagnostic"}}}, "public diagnostic check"),
        ({"Error": "private diagnostic"}, "public diagnostic check"),
        ({"plans": {"plans": {"errors": {"Q1": "private"}}}}, "public diagnostic check"),
        ({"queries": {"q1": {"Plan_Capture_Error": "private"}}}, "public diagnostic check"),
        ({"Errors": {"q1": "private diagnostic"}}, "public diagnostic check"),
        ({"queries": {"q1": {"plan": {"error": "private diagnostic"}}}}, "public diagnostic check"),
        ({"queries": {"q1": {"plan": ["private diagnostic"]}}}, "public diagnostic check"),
        ({"queries": {"q1": {"plan": {"logical_root": "private diagnostic"}}}}, "public diagnostic check"),
        ({"queries": [], "errors": {"q1": "synthetic diagnostic"}}, "public diagnostic check"),
        ([{"error": "unknown column synthetic-example"}], "expected a plan companion object"),
        ({"timings": {"/Users/synthetic-user/private/data.csv": 1}}, "public path check"),
    ],
)
def test_unsafe_plan_companion_refuses_migration_before_any_write(tmp_path: Path, write, payload, reason) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes(payload))
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}

    with pytest.raises(ValueError, match=reason) as caught:
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert "synthetic" not in str(caught.value)
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"plans": {"errors": {"synthetic-private-column": "failure"}}}, "unsafe query ID"),
        ({"queries": [{"id": "q1", "query_plan": {"raw_explain_output": "synthetic"}}]}, "public diagnostic check"),
        ({"queries": [{"id": "q1", "extra": [{"plan_capture_error": "synthetic"}]}]}, "public diagnostic check"),
        ({"queries": [{"id": "q1", "extra": {"plan_capture_reason": "synthetic"}}]}, "public diagnostic check"),
        ({"plans": {"queries": {"q2": {"plan": {}}}}}, "public diagnostic check"),
        ({"plans": {"queries": {}, "plans_captured": 1}}, "inconsistent captured plan count"),
        ({"plans": {"queries": "private diagnostic"}}, "public diagnostic check"),
        ({"plans": {"queries": {"q1": {"error": "private diagnostic"}}}}, "public diagnostic check"),
        ({"plans": {"Error": "private diagnostic"}}, "public diagnostic check"),
        ({"plans": {"Errors": {"q1": "private diagnostic"}}}, "public diagnostic check"),
        ({"plans": {"queries": {"q1": {"plan": {"error": "private diagnostic"}}}}}, "public diagnostic check"),
        ({"plans": {"queries": {"q1": {"plan": ["private diagnostic"]}}}}, "public diagnostic check"),
        ({"metadata": {"/Users/synthetic-user/private/data.csv": 0}}, "public path check"),
    ],
)
def test_unsafe_primary_refuses_migration_before_any_write(tmp_path: Path, write, extra, reason) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    bundle.write_bytes(canonical_json_bytes(json.loads(bundle.read_bytes()) | extra))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match=reason) as caught:
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert "synthetic" not in str(caught.value)
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("write", [False, True])
def test_plan_rewrite_requires_submission_manifest(tmp_path: Path, write: bool) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    manifest.unlink()
    bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes({"errors": {"q1": "private"}}))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="requires a submission manifest"):
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize(
    "payload",
    [
        {"queries": {"q1": {"plan": {"query_id": "Q2"}}}},
        {"queries": {"q1": {"plan": {"query_id": "Authorization: Bearer synthetic"}}}},
        {"queries": {"q1": {"plan": {"logical_root": {"properties": {"plan_text": "synthetic"}}}}}},
        {"capture_failures": -1, "errors": []},
        {"capture_failures": True, "errors": {"q1": "private"}},
        {"capture_failures": 0, "errors": [{"query_id": "Q1", "error": "private"}]},
        {"capture_failures": 2, "errors": [{"query_id": "Q1"}, {"query_id": "1"}]},
        {"capture_failures": 2, "errors": ["private", "private"]},
    ],
)
def test_unverifiable_plan_evidence_stops_migration(tmp_path: Path, inline: bool, write: bool, payload: dict) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    if inline:
        bundle.write_bytes(canonical_json_bytes(json.loads(bundle.read_bytes()) | {"plans": payload}))
    else:
        bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes(payload))
    _bind_source(bundle, manifest)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ValueError, match="diagnostic check|failure count") as error:
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert "synthetic" not in str(error.value)
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_unknown_capture_reason_is_not_a_public_diagnostic(tmp_path: Path) -> None:
    from benchbox.validation.bundle import unanonymized_plans_findings

    bundle, _, manifest = _write_fixture(tmp_path)
    data = json.loads(bundle.read_bytes())
    data["queries"][0]["plan_capture_reason"] = "unknown column synthetic_private_column"
    assert unanonymized_plans_findings(data, primary=data)
    bundle.write_bytes(canonical_json_bytes(data))
    _bind_source(bundle, manifest)
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert "plan_capture_reason" not in json.loads(bundle.read_bytes())["queries"][0]


@pytest.mark.parametrize("suffix", [".tuning.json", ".applied.json"])
def test_paths_in_companion_keys_refuse_the_entire_migration(tmp_path: Path, suffix: str) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    companion = bundle.with_suffix(suffix)
    companion.write_bytes(canonical_json_bytes({"timings": {"/Users/synthetic-user/private/file": 1}}))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="public path check"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


def test_plan_migration_requires_the_publisher_to_find_its_manifest(tmp_path: Path) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    wrong_case = bundle.with_suffix(".MANIFEST.JSON")
    manifest.rename(wrong_case)
    if manifest.exists():
        pytest.skip("filesystem resolves both spellings")
    bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes({"errors": {"q1": "private"}}))
    with pytest.raises(ValueError, match="does not cover"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")


def test_migration_redacts_standalone_applied_statements(tmp_path: Path) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    applied = bundle.with_suffix(".applied.json")
    statements = [{"statement": "SELECT private_column", "error": "unknown private_column", "status": "failed"}]
    applied.write_bytes(canonical_json_bytes({"statements": statements}))
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert json.loads(applied.read_bytes())["statements"] == [{"status": "failed", "statement_redacted": True}]
    hashes = json.loads(manifest.read_bytes())["companion_hashes"]
    assert hashes[applied.name] == hashlib.sha256(applied.read_bytes()).hexdigest()


def test_plan_companion_is_bound_to_the_correct_primary(tmp_path: Path) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    manifest.write_bytes(canonical_json_bytes({"bundle_file": "other.json"}))
    companion = bundle.with_suffix(".plans.json")
    companion.write_bytes(canonical_json_bytes({"errors": {"q1": "private"}}))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="does not cover"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("write", [False, True])
def test_migration_refuses_companions_the_publisher_cannot_find(tmp_path: Path, write: bool) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    companion = bundle.with_suffix(".PLANS.JSON")
    companion.write_bytes(canonical_json_bytes({"errors": {"q1": "private"}}))
    before = {path: path.read_bytes() for path in (bundle, manifest, companion)}
    with pytest.raises(ValueError, match="expected canonical companion filename"):
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize(
    "malformed",
    [
        {"receipt": "private_customer_catalog"},
        {"receipt": {"observed": ["private_customer_catalog"]}},
        {"receipt": {"entries": {"error": "private_customer_catalog"}}},
        {"receipt": {"dropped": [None]}},
        {"statements": ["private_customer_catalog"]},
        {"satisfied": "private_customer_catalog"},
        {"drift_check": "private_customer_catalog"},
    ],
)
def test_malformed_applied_records_never_reach_the_archive(tmp_path: Path, malformed) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    bundle.with_suffix(".applied.json").write_bytes(canonical_json_bytes(malformed))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="expected") as caught:
        migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert "private_customer_catalog" not in str(caught.value)
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("receipt", ["private_customer_catalog", {"observed": ["private_customer_catalog"]}])
def test_inline_applied_receipts_use_the_same_shape_checks(tmp_path: Path, write, receipt) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    data = json.loads(bundle.read_bytes())
    data["platform"]["tuning"] = {"applied": {"receipt": receipt}}
    bundle.write_bytes(canonical_json_bytes(data))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="expected") as caught:
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert "private_customer_catalog" not in str(caught.value)
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("role", ["primary", "plans", "manifest"])
def test_migration_does_not_follow_or_replace_json_links(tmp_path: Path, role, write) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    bundle, _, manifest = _write_fixture(archive)
    link = {"primary": bundle, "plans": bundle.with_suffix(".plans.json"), "manifest": manifest}[role]
    target = tmp_path / "external.json"
    target.write_bytes(link.read_bytes() if link.is_file() else b'{"errors":{"q1":"private"}}')
    original = target.read_bytes()
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    before = {path: path.read_bytes() for path in archive.glob("*.json")}
    with pytest.raises(ValueError, match="non-symlink"):
        migrate(bundles_dir=archive, write=write, manifest_path=archive / "migration.manifest.json")
    assert link.is_symlink() and link.resolve() == target
    assert target.read_bytes() == original
    assert {path: path.read_bytes() for path in archive.glob("*.json")} == before


@pytest.mark.parametrize("write", [False, True])
def test_matching_query_ids_do_not_prove_plan_companion_ownership(tmp_path: Path, write: bool) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    plans = {"run_id": "unrelated-run", "errors": {"q1": "private"}}
    bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes(plans))
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    with pytest.raises(ValueError, match="companion run_id does not match"):
        migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == before


def test_inline_requested_tuning_matches_standalone_and_is_stable(tmp_path: Path) -> None:
    bundle, companion, manifest = _write_fixture(tmp_path)
    data = json.loads(bundle.read_bytes())
    requested = {"table_tunings": {"private_customer_catalog": {"clustering": ["private_customer_id"]}}}
    data["platform"]["tuning"] = {"requested": requested}
    bundle.write_bytes(canonical_json_bytes(data))
    companion.write_bytes(canonical_json_bytes({"requested": requested}))
    _bind_source(bundle, manifest, companion)
    plans = {"run_id": data["run"]["id"], "errors": {"q1": "private"}}
    bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes(plans))
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    public = json.loads(bundle.read_bytes())["platform"]["tuning"]["requested"]
    assert public == json.loads(companion.read_bytes())["requested"]
    assert "private_customer" not in json.dumps(public)
    assert public["table_tunings"]
    preview = migrate(bundles_dir=tmp_path, write=False, manifest_path=tmp_path / "migration.manifest.json")
    assert preview["summary"]["changed_bundles"] == 0


def test_ambiguous_companions_are_not_migrated(tmp_path: Path) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    first = bundle.with_suffix(".plans.json")
    first.write_bytes(canonical_json_bytes({"errors": {"q1": "private"}}))
    other = bundle.with_suffix(".PLANS.JSON")
    if other.exists():
        pytest.skip("filesystem does not allow names differing only in case")
    other.write_bytes(canonical_json_bytes({"queries": {}}))
    with pytest.raises(ValueError, match="ambiguous"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert json.loads(first.read_bytes())["errors"]["q1"] == "private"


def test_migration_does_not_restore_private_diagnostic_scope(tmp_path: Path) -> None:
    bundle, _, _ = _write_fixture(tmp_path)
    plans = bundle.with_suffix(".plans.json")
    errors = [{"query_id": "192.0.2.1", "error": "private", "iteration": 2, "reason": "timeout"}]
    plans.write_bytes(canonical_json_bytes({"errors": errors, "capture_failures": 1}))
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    public = json.loads(plans.read_bytes())
    assert public["capture_failures"] == 1
    assert public["errors"] == [
        {"error": "Plan capture failed; details withheld.", "iteration": 2, "reason": "timeout"}
    ]


@pytest.mark.parametrize("inline", [False, True])
def test_migration_preserves_captured_query_ids_and_distinct_counts(tmp_path: Path, inline: bool) -> None:
    bundle, _, manifest = _write_fixture(tmp_path)
    primary = json.loads(bundle.read_bytes())
    primary["queries"] = [{**primary["queries"][0], "id": key} for key in ("path", "machine_id", "Q14a")]
    primary["summary"]["queries"] = 3
    keys = ("path", "machine_id", "14a#0:", "Q14a#1:throughput:2", "Q14a#2")
    entry = {"plan": {"logical_root": {"operator_type": "Scan"}}}
    plans = {"plans_captured": 3, "queries": dict.fromkeys(keys, entry)}
    if inline:
        primary["plans"] = plans
    else:
        bundle.with_suffix(".plans.json").write_bytes(canonical_json_bytes(plans))
    bundle.write_bytes(canonical_json_bytes(primary))
    _bind_source(bundle, manifest)
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    public = (
        json.loads(bundle.read_bytes())["plans"]
        if inline
        else json.loads(bundle.with_suffix(".plans.json").read_bytes())
    )
    assert public == plans


def test_legacy_plan_error_map_keeps_valid_query_ids(tmp_path: Path) -> None:
    bundle, tuning, manifest = _write_fixture(tmp_path)
    primary = json.loads(bundle.read_bytes())
    primary["queries"] = [{**primary["queries"][0], "id": key} for key in ("Q14a", "Q1.2")]
    primary["summary"]["queries"] = 2
    bundle.write_bytes(canonical_json_bytes(primary))
    _bind_source(bundle, manifest)
    plans = bundle.with_suffix(".plans.json")
    plans.write_bytes(canonical_json_bytes({"errors": {"Q14a": "private", "Q1.2": "private"}}))
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    expected = dict.fromkeys(["Q14a", "Q1.2"], "Plan capture failed; details withheld.")
    assert json.loads(plans.read_bytes())["errors"] == expected
    assert json.loads(manifest.read_bytes())["companion_hashes"] == {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in (plans, tuning)
    }


def test_second_dry_run_is_a_noop_after_write(tmp_path: Path) -> None:
    _write_fixture(tmp_path)
    migration_manifest = tmp_path / "migration.manifest.json"
    migrate(bundles_dir=tmp_path, write=True, manifest_path=migration_manifest)

    result = migrate(bundles_dir=tmp_path, write=False, manifest_path=migration_manifest)

    assert result["summary"]["changed_bundles"] == 0
    assert result["summary"]["manifest_changes"] == 0


def test_existing_migration_manifest_refuses_before_mutating_inputs(tmp_path: Path) -> None:
    bundle, companion, manifest = _write_fixture(tmp_path)
    migration_manifest = tmp_path / "migration.manifest.json"
    migration_manifest.write_text('{"migration": "results-explorer-public-path-privacy-v1"}', encoding="utf-8")
    before = {path: path.read_bytes() for path in (bundle, companion, manifest, migration_manifest)}

    with pytest.raises(FileExistsError, match="requires a new --manifest path"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=migration_manifest)

    assert {path: path.read_bytes() for path in before} == before


def test_existing_manifest_refuses_companion_only_changes(tmp_path: Path) -> None:
    bundle = tmp_path / "run.json"
    companion = tmp_path / "run.tuning.json"
    clean = _bundle()
    clean["metadata"] = {"note": "clean"}
    bundle.write_bytes(canonical_json_bytes(clean))
    companion.write_text(json.dumps({"source_file": "/Users/alice/private/tuning.json"}), encoding="utf-8")

    migration_manifest = tmp_path / "migration.manifest.json"
    migration_manifest.write_text('{"migration": "results-explorer-public-path-privacy-v1"}', encoding="utf-8")
    before = {path: path.read_bytes() for path in (bundle, companion, migration_manifest)}

    preview = migrate(bundles_dir=tmp_path, write=False, manifest_path=tmp_path / "unused.json")
    assert preview["summary"]["changed_bundles"] == 0
    assert preview["summary"]["companion_changes"] == 1

    with pytest.raises(FileExistsError, match="companion_changes=1"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=migration_manifest)

    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("attested", [False, True])
def test_unchanged_legacy_plan_preserves_bytes_with_or_without_attestation(tmp_path: Path, attested: bool) -> None:
    primary, _, manifest = _write_fixture(tmp_path)
    migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "first.manifest.json")
    plans = primary.with_suffix(".plans.json")
    tree = {"operator_id": "1", "operator_type": "Scan", "children": [], "filter_expressions": []}
    plans.write_bytes(canonical_json_bytes({"queries": {"q1": {"plan": {"logical_root": tree}}}}))
    if attested:
        _bind_source(primary, manifest, plans)
        data = json.loads(manifest.read_bytes())
        data["sql_translator_version"] = {
            "version": "1.2.3",
            "fork_sha": "a" * 40,
            "upstream_sha": "b" * 40,
            "wheel_sha256": "c" * 64,
            "evidence": "Reconciled wheel table.",
        }
        manifest.write_text(json.dumps(data), encoding="utf-8")
    else:
        manifest.unlink()
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    result = migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "first.manifest.json")
    assert result["summary"]["companion_changes"] == result["summary"]["manifest_changes"] == 0
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("write", [False, True])
def test_corpus_ledgers_remain_separate_from_submission_manifests(tmp_path: Path, write: bool) -> None:
    primary, _, _ = _write_fixture(tmp_path)
    ledgers = {}
    for field in ("attestation", "reason"):
        path = tmp_path / f"archive-{field}.manifest.json"
        ledgers[path] = canonical_json_bytes({field: "CPU identity", "bundles": [primary.name], "totals": {"count": 1}})
        path.write_bytes(ledgers[path])
    result = migrate(bundles_dir=tmp_path, write=write, manifest_path=tmp_path / "migration.manifest.json")
    assert len(result["bundles"]) == 1
    assert result["summary"]["changed_bundles"] == 1
    assert all(path.read_bytes() == expected for path, expected in ledgers.items())


@pytest.mark.parametrize("binding", [{"bundle_file": "missing.json"}, {"bundle_hash": "bad"}, {"companion_hashes": {}}])
def test_ledger_fields_cannot_hide_unbound_submission_files(tmp_path: Path, binding: dict) -> None:
    primary, _, _ = _write_fixture(tmp_path)
    original = primary.read_bytes()
    ledger = {"bundles": [], "totals": {}, "attestation": "CPU identity"}
    (tmp_path / "other.manifest.json").write_bytes(canonical_json_bytes(ledger | binding))
    with pytest.raises(ValueError, match="does not cover"):
        migrate(bundles_dir=tmp_path, write=True, manifest_path=tmp_path / "migration.manifest.json")
    assert primary.read_bytes() == original


def test_companion_hash_uses_sanitized_bytes_in_dry_run(tmp_path: Path) -> None:
    bundle, companion, manifest = _write_fixture(tmp_path)
    result = migrate(bundles_dir=tmp_path, write=False, manifest_path=tmp_path / "migration.json")
    entry = result["bundles"][0]
    assert entry["companion_changes"][0]["old_sha256"] == hashlib.sha256(companion.read_bytes()).hexdigest()
    assert entry["companion_changes"][0]["new_sha256"] != entry["companion_changes"][0]["old_sha256"]
    assert json.loads(manifest.read_bytes())["bundle_hash"] == hashlib.sha256(bundle.read_bytes()).hexdigest()
