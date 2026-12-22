from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from scripts import corpus_compliance_snapshot, generate_corpus_inventory, verify_seed_intake as verifier

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CELL_REL = "tpch/duckdb/sf0.01/"
CELL_PREFIX = verifier.BUNDLES_PREFIX + CELL_REL
LEGACY = "tpch_sf001_duckdb_sql_20261202_041649_ba3331c2.json"
NEW = "tpch_sf001_duckdb_sql_20260201_000000_bbbbbbbb.json"
NEW_PLANS = NEW[: -len(".json")] + ".plans.json"
NEW_MANIFEST = NEW[: -len(".json")] + ".manifest.json"
SUFFIX = "tpch--duckdb--sf0.01"
CELL_LABEL = "tpch / duckdb / sf0.01"
FIXTURE = (
    Path(verifier.__file__).resolve().parents[1] / CELL_PREFIX / "tpch_sf001_duckdb_sql_20261206_070322_85470527.json"
)
POLARS_TEXT = FIXTURE.parents[2] / "polars-df/sf0.01/tpch_sf001_polars_df_20261217_203221_31559c61.json"
REFERENCE_BUNDLES = (
    CELL_REL + LEGACY,
    "tpch/datafusion/sf0.01/tpch_sf001_datafusion_sql_20261202_042121_bf29d14c.json",
    "tpch/polars-df/sf0.01/tpch_sf001_polars_df_20261202_041731_10152ebd.json",
)
LEGACY_MANIFEST = CELL_PREFIX + LEGACY.replace(".json", ".manifest.json")
BUNDLE_ARTIFACT = f"seed-bundle--{SUFFIX}"
STATUS_ARTIFACT = f"seed-status--{SUFFIX}"
STATUS_FILE = f"{SUFFIX}.txt"
DERIVED = {"inventory": verifier.INVENTORY_PATH, "compliance": verifier.COMPLIANCE_PATH, "ledger": verifier.LEDGER_PATH}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canon(payload: Any) -> bytes:
    return (json.dumps(payload, indent=1, sort_keys=True) + "\n").encode()


def primary_bytes(run_id: str) -> bytes:
    payload = json.loads(FIXTURE.read_bytes())
    payload["run"]["id"] = run_id
    return canon(payload)


def manifest_for(files: dict[str, bytes], **over: Any) -> bytes:
    manifest = {
        "bundle_file": NEW,
        "bundle_hash": sha(files[NEW]),
        "companion_hashes": {
            name: sha(data)
            for name, data in files.items()
            if name not in (NEW, NEW_MANIFEST) and name.endswith(".plans.json")
        },
        "manifest_version": "1.0",
        "producer": "ci",
        "funding": "unspecified",
        "result_source": "internal",
        "submitted_by": "maintainer",
    }
    return canon({**manifest, **over})


def new_files() -> dict[str, bytes]:
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans["run_id"] = "bbbbbbbb"
    files = {NEW: primary_bytes("bbbbbbbb"), NEW_PLANS: canon(plans)}
    files[NEW_MANIFEST] = manifest_for(files)
    return files


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repo),
            *args,
        ],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.strip()


def write(repo: Path, rel: str, data: bytes) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.repo = tmp_path / "repo"
        self.artifacts = tmp_path / "artifacts"
        self.report = tmp_path / "report.json"
        self.ledger_module = verifier.load_ledger_module()

    def advance_pub(self) -> str:
        tip = git(self.repo, "commit-tree", "-p", "pub", "-m", "advance", "pub^{tree}")
        git(self.repo, "branch", "-f", "pub", tip)
        return tip

    def docs(self, main_commit: str) -> dict[str, Any]:
        seed = self.ledger_module.build_seed("pub", repo_root=self.repo, main_ref=main_commit)
        seed["main_source"] = verifier.LEDGER_MAIN_SOURCE
        bundles = self.repo / verifier.BUNDLES_PREFIX
        snapshot, medians = corpus_compliance_snapshot._compute(bundles)
        return {
            "inventory": generate_corpus_inventory.generate_inventory(bundles),
            "compliance": json.loads(corpus_compliance_snapshot.render(snapshot, medians)),
            "ledger": seed,
        }

    def write_docs(self, docs: dict[str, Any]) -> None:
        for key, path in DERIVED.items():
            doc = docs[key]
            representation = (
                corpus_compliance_snapshot.render(doc["results"], doc["identity_medians"])
                if key == "compliance"
                else json.dumps(doc, indent=2) + "\n"
            )
            write(self.repo, path, representation.encode())

    def build(
        self,
        *,
        docs_tweak: Callable[[dict[str, Any]], None] | None = None,
        files_tweak: Callable[[dict[str, bytes]], None] | None = None,
        extra_head: dict[str, bytes] | None = None,
        artifact_tweak: Callable[[Path], None] | None = None,
        status: str = "eligible",
        base_after_advance: bool = False,
        precut_ledger: bool = False,
        reference_bundles: tuple[str, ...] = REFERENCE_BUNDLES,
        older_producer: bool = False,
    ) -> None:
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        workflow = Path(verifier.__file__).resolve().parents[1] / verifier.SEED_WORKFLOW
        if older_producer:
            write(self.repo, verifier.SEED_WORKFLOW, b"name: older producer\n")
            self.old_producer = commit_all(self.repo, "older measurement workflow")
        write(self.repo, verifier.SEED_WORKFLOW, workflow.read_bytes())
        for rel in reference_bundles:
            path = verifier.BUNDLES_PREFIX + rel
            write(self.repo, path, (workflow.parents[2] / path).read_bytes())
        write(self.repo, LEGACY_MANIFEST, canon({"result_source": "internal", "funding": "personal"}))
        seed_commit = commit_all(self.repo, "legacy")
        git(self.repo, "branch", "pub", seed_commit)
        self.first_pub = seed_commit
        if base_after_advance:
            self.advance_pub()
        added = new_files()
        if files_tweak:
            stamped = added[NEW_MANIFEST]
            files_tweak(added)
            if added.get(NEW_MANIFEST) == stamped:
                added[NEW_MANIFEST] = manifest_for(added)
        base_docs = self.docs(seed_commit)
        if precut_ledger:
            write(self.repo, CELL_PREFIX + NEW, added[NEW])
            base_docs["ledger"] = self.ledger_module.build_seed("pub", repo_root=self.repo)
            (self.repo / CELL_PREFIX / NEW).unlink()
        self.write_docs(base_docs)
        self.base = commit_all(self.repo, "base")

        for name, data in added.items():
            write(self.repo, CELL_PREFIX + name, data)
        stage = commit_all(self.repo, "stage")
        docs = self.docs(stage)
        if precut_ledger:
            for field in verifier.LEDGER_FREE_FIELDS:
                docs["ledger"][field] = base_docs["ledger"][field]
        if docs_tweak:
            docs_tweak(docs)
        self.write_docs(docs)
        for rel, data in (extra_head or {}).items():
            write(self.repo, rel, data)
        self.head = commit_all(self.repo, "head")

        cell = self.artifacts / BUNDLE_ARTIFACT
        cell.mkdir(parents=True)
        state = self.artifacts / STATUS_ARTIFACT
        state.mkdir()
        (state / STATUS_FILE).write_text(f"{CELL_LABEL}\t{status}\n", encoding="utf-8")
        if status == verifier.ELIGIBLE:
            for name, data in added.items():
                (cell / name).write_bytes(data)
        self.cell = cell
        self.state = state
        if artifact_tweak:
            artifact_tweak(self.artifacts)

    def run(self, *extra: str) -> tuple[int, dict[str, Any]]:
        argv = [
            "--base",
            self.base,
            "--head",
            self.head,
            "--artifacts",
            str(self.artifacts),
            "--report",
            str(self.report),
            "--repo",
            str(self.repo),
            "--accepted-ref",
            "pub",
            *extra,
        ]
        code = verifier.main(argv)
        return code, json.loads(self.report.read_text(encoding="utf-8"))


def failing(world: World, fragment: str) -> dict[str, Any]:
    code, report = world.run()
    assert code == 1
    assert report["status"] == "fail"
    assert any(fragment in error for error in report["errors"]), report["errors"]
    return report


def test_clean_candidate_passes_with_bounded_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(tmp_path)
    world.build()
    monkeypatch.chdir(tmp_path)
    (tmp_path / NEW.replace(".json", ".manifest.json")).write_text('{"sql_translator_version":"invalid"}')
    write(world.repo, LEGACY_MANIFEST, canon({"result_source": "internal", "funding": "grant"}))
    write(world.repo, CELL_PREFIX + NEW, b"not the committed primary")
    code, report = world.run()
    assert report["errors"] == []
    assert code == 0
    assert report["cells"] == {CELL_LABEL: "eligible"}
    assert report["new_files"] == {CELL_PREFIX + name: sha(data) for name, data in sorted(new_files().items())}
    assert set(report["derived"]) == set(DERIVED.values())
    assert all(set(entry) == {"base_sha256", "head_sha256"} for entry in report["derived"].values())
    assert report["roles"] == {
        CELL_PREFIX + NEW: "primary",
        CELL_PREFIX + NEW_PLANS: "plans",
        CELL_PREFIX + NEW_MANIFEST: "manifest",
        verifier.INVENTORY_PATH: "inventory",
        verifier.COMPLIANCE_PATH: "compliance",
        verifier.LEDGER_PATH: "ledger",
    }
    assert report["compliance"]["results_reranked"] == 3
    assert len(report["compliance"]["results_reranked_sha256"]) == 64
    assert report["ledger"]["source_advanced"] is False
    assert len(json.dumps(report)) < 4000


def test_non_eligible_cell_is_reported_not_failed(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    skipped = world.artifacts / "seed-status--ssb--duckdb--sf0.1"
    skipped.mkdir()
    (skipped / "ssb--duckdb--sf0.1.txt").write_text("ssb / duckdb / sf0.1\tjob_failed\n", encoding="utf-8")
    code, report = world.run()
    assert report["errors"] == []
    assert code == 0
    assert report["cells"]["ssb / duckdb / sf0.1"] == "job_failed"


def test_ineligible_status_with_files_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(artifact_tweak=lambda root: (world.state / STATUS_FILE).write_text(f"{CELL_LABEL}\tjob_failed\n"))
    failing(world, "files were uploaded")


def test_artifact_bytes_must_match_head_blob(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(artifact_tweak=lambda root: (world.cell / NEW).write_bytes(primary_bytes("bbbbbbbb") + b" "))
    failing(world, "head bytes differ")


def test_symlink_in_artifacts_is_refused(tmp_path: Path) -> None:
    def tweak(root: Path) -> None:
        (world.cell / NEW_PLANS).unlink()
        os.symlink(world.cell / NEW, world.cell / NEW_PLANS)

    world = World(tmp_path)
    world.build(artifact_tweak=tweak)
    failing(world, "not a regular file")


def test_companion_run_id_must_match_primary(tmp_path: Path) -> None:
    def tweak(files: dict[str, bytes]) -> None:
        files[NEW_PLANS] = canon({"run_id": "cccccccc"})

    world = World(tmp_path)
    world.build(files_tweak=tweak)
    failing(world, "run_id does not match primary")


def test_primary_run_id_must_match_file_name(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(files_tweak=lambda files: files.update({NEW: primary_bytes("dddddddd")}))
    failing(world, "does not match the file name run ID")


@pytest.mark.parametrize("producer", [None, "manual", "maintainer", "CI"])
def test_a_seed_manifest_must_record_producer_ci(tmp_path: Path, producer: str | None) -> None:
    def tweak(files: dict[str, bytes]) -> None:
        manifest = json.loads(manifest_for(files))
        manifest.pop("producer")
        if producer is not None:
            manifest["producer"] = producer
        files[NEW_MANIFEST] = canon(manifest)

    world = World(tmp_path)
    world.build(files_tweak=tweak)
    failing(world, "must record producer 'ci'")


def test_a_seed_bundle_without_a_manifest_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(files_tweak=lambda files: files.pop(NEW_MANIFEST))
    failing(world, "missing manifest recording producer 'ci'")


@pytest.mark.parametrize(
    "over",
    [
        {"bundle_hash": "0" * 64},
        {"companion_hashes": {}},
        {"bundle_file": "other.json"},
        {"manifest_version": "9.9"},
        {"result_source": "community"},
        {"submitted_by": "someone"},
        {"unexpected": True},
    ],
)
def test_a_seed_manifest_must_describe_exactly_the_staged_files(tmp_path: Path, over: dict) -> None:
    world = World(tmp_path)
    world.build(files_tweak=lambda files: files.update({NEW_MANIFEST: manifest_for(files, **over)}))
    code, report = world.run()
    assert code == 1 and any(NEW_MANIFEST in error for error in report["errors"]), report["errors"]


def test_a_manifest_name_that_differs_only_in_case_is_not_a_manifest() -> None:
    assert verifier.file_role(NEW.replace(".json", ".MANIFEST.json")) is None


def test_a_manifest_without_its_primary_in_the_cell_is_refused(tmp_path: Path) -> None:
    stray = NEW.replace("bbbbbbbb", "cccccccc").replace(".json", ".manifest.json")
    world = World(tmp_path)
    world.build(files_tweak=lambda files: files.update({stray: manifest_for(files)}))
    failing(world, "manifest has no primary")


@pytest.mark.parametrize("suffix", [".applied.json", ".override.json", ".tuning.json"])
def test_manifest_and_override_files_are_refused(tmp_path: Path, suffix: str) -> None:
    name = NEW[: -len(".json")] + suffix
    world = World(tmp_path)
    world.build(files_tweak=lambda files: files.update({name: canon({"bundle_file": NEW})}))
    failing(world, "not an allowed primary or plans companion")


@pytest.mark.parametrize(
    "extra",
    [
        {"README.md": b"x\n"},
        {verifier.BUNDLES_PREFIX + "tpch/duckdb/sf10/tpch_sf10_duckdb_sql_20260201_000000_eeeeeeee.json": b"{}\n"},
        {CELL_PREFIX + "tpch_sf1_duckdb_sql_20260301_000000_ffffffff.json": b"{}\n"},
        {CELL_PREFIX + LEGACY: b"{}\n"},
    ],
    ids=["unrelated", "other-cell", "unlisted-in-cell", "modified-legacy"],
)
def test_head_changes_outside_trusted_artifacts_are_refused(tmp_path: Path, extra: dict[str, bytes]) -> None:
    world = World(tmp_path)
    world.build(extra_head=extra)
    failing(world, "disallowed change")


def test_executable_mode_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    git(world.repo, "update-index", "--chmod=+x", CELL_PREFIX + NEW)
    git(world.repo, "commit", "-q", "-m", "mode")
    world.head = git(world.repo, "rev-parse", "HEAD")
    failing(world, "disallowed change")


def test_vacuous_run_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(artifact_tweak=lambda root: [(world.cell / name).unlink() for name in new_files()])
    failing(world, "vacuous")


def test_bundle_without_status_is_refused(tmp_path: Path) -> None:
    import shutil

    world = World(tmp_path)
    world.build(artifact_tweak=lambda root: shutil.rmtree(root / STATUS_ARTIFACT))
    failing(world, "has no status artifact")


def test_status_cell_label_must_match_artifact(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(artifact_tweak=lambda root: (world.state / STATUS_FILE).write_text("tpch / duckdb / sf10\teligible\n"))
    failing(world, "status file names cell")


def test_stray_artifact_root_entry_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(artifact_tweak=lambda root: (root / "other-artifact").mkdir())
    failing(world, "unexpected artifacts root entry")


def test_pinned_accepted_source_must_match(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    code, report = world.run("--expect-accepted-source", "0" * 40)
    assert code == 1
    assert any("expected" in error for error in report["errors"])


def test_existing_inventory_entry_change_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(docs_tweak=lambda docs: docs["inventory"]["bundles"][0].update(trust_label="vendor"))
    failing(world, "removed or changed")


def test_compliance_change_beyond_rank_and_total_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(
        docs_tweak=lambda docs: docs["compliance"]["results"][CELL_REL + LEGACY]["rule"].update({"class": "power_only"})
    )
    failing(world, "changes more than rank and total")


@pytest.mark.parametrize("field", ["exclusion_reason", "score"])
def test_ranking_withdrawal_or_score_change_is_refused(tmp_path: Path, field: str) -> None:
    value = "withdrawn" if field == "exclusion_reason" else 2.0
    world = World(tmp_path)
    world.build(
        docs_tweak=lambda docs: docs["compliance"]["results"][CELL_REL + LEGACY]["today"]["ranks"]["subscale"].update(
            {field: value}
        )
    )
    failing(world, "changes more than rank and total")


def test_losing_a_rank_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(
        docs_tweak=lambda docs: docs["compliance"]["results"][CELL_REL + LEGACY]["today"]["ranks"]["subscale"].update(
            rank=None
        )
    )
    failing(world, "gains or loses a rank")


def test_compliance_result_removal_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(docs_tweak=lambda docs: docs["compliance"]["results"].pop(CELL_REL + LEGACY))
    failing(world, "withdraws")


def test_compliance_added_results_must_be_new_primaries(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(docs_tweak=lambda docs: docs["compliance"]["results"].pop(CELL_REL + NEW))
    failing(world, "added results differ")


@pytest.mark.parametrize("field", ["bundle_sha256", "cohorts", "summary"])
def test_candidate_inventory_requires_regenerated_values(tmp_path: Path, field: str) -> None:
    def tweak(docs: dict[str, Any]) -> None:
        inventory = docs["inventory"]
        if field == "bundle_sha256":
            entry = next(entry for entry in inventory["bundles"] if entry["file"] == CELL_REL + NEW)
            entry[field] = "f" * 64
        elif field == "cohorts":
            inventory[field][next(iter(inventory[field]))].pop()
        else:
            inventory[field]["total_bundles"] += 1

    world = World(tmp_path)
    world.build(docs_tweak=tweak)
    assert "roles" not in failing(world, "differs from the regenerated candidate inventory")


@pytest.mark.parametrize("change", ["classification", "stale_rank", "median"])
def test_candidate_compliance_requires_regenerated_values(tmp_path: Path, change: str) -> None:
    def tweak(docs: dict[str, Any]) -> None:
        compliance = docs["compliance"]
        if change == "classification":
            compliance["results"][CELL_REL + NEW]["rule"]["class"] = "power_only"
        elif change == "stale_rank":
            rank = compliance["results"][CELL_REL + LEGACY]["today"]["ranks"]["subscale"]
            rank["rank"] -= 1
        else:
            compliance["identity_medians"]["today"].clear()

    world = World(tmp_path)
    world.build(docs_tweak=tweak)
    assert "roles" not in failing(world, "differs from the regenerated candidate compliance snapshot")


def test_candidate_compliance_requires_canonical_representation(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    path = world.repo / verifier.COMPLIANCE_PATH
    path.write_bytes(canon(json.loads(path.read_bytes())))
    world.head = commit_all(world.repo, "reformat compliance")
    assert "roles" not in failing(world, "differs from the regenerated candidate compliance snapshot")


def test_candidate_can_leave_an_existing_ordinal_rank_unchanged(tmp_path: Path) -> None:
    def slower_candidate(files: dict[str, bytes]) -> None:
        payload = json.loads(files[NEW])
        for query in payload["queries"]:
            query["ms"] *= 3
        files[NEW] = canon(payload)

    world = World(tmp_path)
    world.build(files_tweak=slower_candidate)
    git_reader = verifier.Git(world.repo)
    before, after = (
        json.loads(git_reader.blob(commit, verifier.COMPLIANCE_PATH))["results"][CELL_REL + LEGACY]["today"]["ranks"][
            "subscale"
        ]
        for commit in (world.base, world.head)
    )
    assert before["rank"] == after["rank"] == 1
    assert after["total"] == before["total"] + 1
    code, report = world.run()
    assert code == 0, report["errors"]
    assert report["roles"][CELL_PREFIX + NEW] == "primary"


def test_matching_metadata_does_not_bypass_corpus_validation(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(reference_bundles=REFERENCE_BUNDLES[:2])
    assert "roles" not in failing(world, "candidate bundle data fails corpus validation")


def test_accepted_ref_may_advance_after_seed_generation(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    world.advance_pub()
    code, report = world.run()
    assert report["errors"] == []
    assert code == 0


def test_head_ledger_may_claim_a_newer_reachable_source(tmp_path: Path) -> None:
    def tweak(docs: dict[str, Any]) -> None:
        world.advance_pub()
        docs["ledger"] = world.docs(git(world.repo, "rev-parse", "HEAD"))["ledger"]

    world = World(tmp_path)
    world.build(docs_tweak=tweak)
    code, report = world.run()
    assert report["errors"] == []
    assert code == 0
    assert report["ledger"]["source_advanced"] is True


def test_head_ledger_source_older_than_base_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(base_after_advance=True, docs_tweak=lambda docs: docs["ledger"].update(source=world.first_pub))
    failing(world, "older than base source")


def test_head_ledger_source_unreachable_from_accepted_ref_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    stray = git(world.repo, "commit-tree", "-p", "pub", "-m", "stray", "pub^{tree}")
    ledger = json.loads(git(world.repo, "show", f"{world.head}:{verifier.LEDGER_PATH}"))
    ledger["source"] = stray
    write(world.repo, verifier.LEDGER_PATH, (json.dumps(ledger, indent=2) + "\n").encode())
    world.head = commit_all(world.repo, "unreachable")
    failing(world, "not reachable from pub")


@pytest.mark.parametrize(
    "change",
    [
        lambda ledger: ledger.update(count=99),
        lambda ledger: ledger.update(count=float(ledger["count"])),
        lambda ledger: ledger["digests"].update({CELL_PREFIX + LEGACY: "0" * 64}),
        lambda ledger: ledger.update(main_source="2" * 40),
        lambda ledger: ledger.update(extra=[]),
        lambda ledger: ledger.update(generated_at="not a time"),
    ],
    ids=["count", "count-type", "digest", "main-source", "extra-field", "timestamp"],
)
def test_ledger_must_equal_full_regeneration(tmp_path: Path, change: Callable[[dict[str, Any]], Any]) -> None:
    world = World(tmp_path)
    world.build(docs_tweak=lambda docs: change(docs["ledger"]))
    code, report = world.run()
    assert code == 1
    assert any("regenerated candidate ledger" in e or "ISO timestamp" in e for e in report["errors"])


@pytest.mark.parametrize(
    ("path", "error"),
    [
        (verifier.INVENTORY_PATH, "added entries differ"),
        (verifier.COMPLIANCE_PATH, "added results differ"),
        (verifier.LEDGER_PATH, "differs from the regenerated candidate ledger"),
    ],
)
def test_missing_necessary_metadata_is_refused(tmp_path: Path, path: str, error: str) -> None:
    world = World(tmp_path)
    world.build()
    write(world.repo, path, verifier.Git(world.repo).blob(world.base, path))
    world.head = commit_all(world.repo, "stale derived document")
    report = failing(world, error)
    assert "roles" not in report


def test_unchanged_ledger_is_allowed_when_candidate_regeneration_matches(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build(precut_ledger=True)
    code, report = world.run()
    assert code == 0, report["errors"]
    assert verifier.LEDGER_PATH not in report["roles"]
    ledger = report["derived"][verifier.LEDGER_PATH]
    assert ledger["head_sha256"] == ledger["base_sha256"]


def test_archive_data_is_verified_without_extraction(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    archives = tmp_path / "archives"
    archives.mkdir()
    for directory in world.artifacts.iterdir():
        with ZipFile(archives / f"{directory.name}.zip", "w") as bundle:
            for path in directory.iterdir():
                bundle.write(path, path.name)
    world.artifacts = archives
    code, report = world.run("--archives")
    assert code == 0, report["errors"]
    assert report["roles"][CELL_PREFIX + NEW_PLANS] == "plans"
    with ZipFile(archives / f"{BUNDLE_ARTIFACT}.zip", "a") as bundle:
        bundle.writestr("nested/extra.json", b"{}")
    code, report = world.run("--archives")
    assert code == 1
    assert "roles" not in report
    assert "non-regular flat archive entry" in report["errors"][0]


def test_plan_for_unrelated_query_does_not_qualify(tmp_path: Path) -> None:
    def tweak(files: dict[str, bytes]) -> None:
        plans = json.loads(files[NEW_PLANS])
        entry = plans["queries"].pop(next(iter(plans["queries"])))
        entry["plan"]["query_id"] = "unrelated"
        plans["queries"]["unrelated"] = entry
        files[NEW_PLANS] = canon(plans)

    world = World(tmp_path)
    world.build(files_tweak=tweak)
    assert "roles" not in failing(world, "does not identify a primary result query")


@pytest.mark.parametrize("invalid", [{"plan_text": True}, {"logical_root": {}}])
def test_polars_text_plan_must_match_its_consumer_shape(invalid: dict[str, Any]) -> None:
    primary = json.loads(POLARS_TEXT.read_bytes())
    plans = json.loads(POLARS_TEXT.with_suffix(".plans.json").read_bytes())
    verifier.check_plans(primary, plans)
    next(iter(plans["queries"].values()))["plan"].update(invalid)
    with pytest.raises(verifier.Refusal, match="not a supported text plan"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize(
    ("target", "change", "reason"),
    [
        ("entry", {"iteration": 999}, "primary result query execution"),
        ("entry", {"run_type": "nonexistent"}, "primary result query execution"),
        ("plan", {"logical_root": {}}, "no matching logical plan"),
        ("plan", {"platform": "trino"}, "no matching logical plan"),
        ("entry", {"fingerprint": "0" * 64}, "mismatching fingerprint"),
        ("entry", {"fingerprint_version": 999}, "mismatching fingerprint"),
    ],
)
def test_inconsistent_plan_cannot_be_certified(target: str, change: dict[str, Any], reason: str) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    entry = next(iter(plans["queries"].values()))
    (entry if target == "entry" else entry["plan"]).update(change)
    with pytest.raises(verifier.Refusal, match=reason):
        verifier.check_plans(primary, plans)


def test_diagnostics_only_companion_can_qualify_without_claiming_a_captured_plan(tmp_path: Path) -> None:
    def capture_failed(files: dict[str, bytes]) -> None:
        plans = json.loads(files[NEW_PLANS])
        ids = sorted({key.partition("#")[0] for key in plans["queries"]})
        plans.update(
            queries={},
            plans_captured=0,
            capture_failures=len(ids),
            errors=[{"query_id": q, "error": "timeout"} for q in ids],
        )
        files[NEW_PLANS] = canon(plans)

    world = World(tmp_path)
    world.build(files_tweak=capture_failed)
    code, report = world.run()
    assert (code, report["errors"]) == (0, [])
    assert report["roles"][CELL_PREFIX + NEW_PLANS] == "plans"


@pytest.mark.parametrize("diagnostics", [[], [{"query_id": "Q1"}], {"Q1": "timeout"}])
def test_empty_companion_needs_valid_capture_diagnostics(diagnostics: Any) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans.update(queries={}, plans_captured=0, errors=diagnostics)
    with pytest.raises(verifier.Refusal, match="diagnostics"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("change", ["skipped", "missing-iteration", "missing-run-type", "missing-hashes", "truncated"])
def test_plan_role_requires_a_successful_bound_execution_and_verifiable_dag(change: str) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    entry = next(iter(plans["queries"].values()))
    if change == "missing-hashes":
        del entry["fingerprint"], entry["plan"]["plan_fingerprint"]
    elif change == "truncated":
        entry["plan"]["logical_root"]["truncated_at_depth"] = 2
    else:
        for row in primary["queries"]:
            if change == "skipped":
                row["status"] = "SKIPPED"
            else:
                row.pop("iter" if change == "missing-iteration" else "run_type", None)
    reason = {
        "missing-hashes": "fingerprint",
        "truncated": "truncated logical operator",
    }.get(change, "primary result query execution")
    with pytest.raises(verifier.Refusal, match=reason):
        verifier.check_plans(primary, plans)


def test_public_polars_text_must_match_its_recorded_fingerprint() -> None:
    primary = json.loads(POLARS_TEXT.read_bytes())
    plans = json.loads(POLARS_TEXT.with_suffix(".plans.json").read_bytes())
    next(iter(plans["queries"].values()))["fingerprint"] = "0" * 64
    with pytest.raises(verifier.Refusal, match="fingerprint for the public text"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize(
    "change",
    [{"plans_captured": 2}, {"capture_failures": 0}, {"plans_captured": False}, {"capture_failures": -1}],
)
def test_capture_totals_must_be_supported_by_the_companion(change: dict[str, Any]) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans.update(queries={}, plans_captured=0, capture_failures=1, errors=[{"query_id": "1", "error": "timeout"}])
    plans.update(change)
    with pytest.raises(verifier.Refusal, match="does not match the distinct queries"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("identity", [{"query_id": "unrelated"}, {"stream_id": 17}, {"iteration": 999}])
def test_capture_error_must_match_an_uncaptured_execution(identity: dict[str, Any]) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans.update(
        queries={}, plans_captured=0, capture_failures=1, errors=[{"query_id": "1", "error": "timeout", **identity}]
    )
    with pytest.raises(verifier.Refusal, match="diagnostics do not identify"):
        verifier.check_plans(primary, plans)


def test_canonical_bundle_validation_precedes_a_primary_role(tmp_path: Path) -> None:
    def change(files: dict[str, bytes]) -> None:
        primary = json.loads(files[NEW])
        primary["run"]["total_duration_ms"] = -1
        files[NEW] = canon(primary)

    world = World(tmp_path)
    world.build(files_tweak=change)
    assert "roles" not in failing(world, "Negative total_duration_ms")


@pytest.mark.parametrize("flag", [True, False])
def test_capture_cell_needs_a_companion_even_if_primary_omits_the_request(tmp_path: Path, flag: bool) -> None:
    def change(files: dict[str, bytes]) -> None:
        primary = json.loads(files[NEW])
        primary["execution"]["capture_plans"] = flag
        files[NEW] = canon(primary)
        del files[NEW_PLANS]

    world = World(tmp_path)
    world.build(files_tweak=change)
    assert "roles" not in failing(world, "no plans companion")


def test_variant_claims_without_historical_plan_bytes_cannot_be_certified() -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    entry = next(iter(plans["queries"].values()))
    entry.update(fingerprint_varied=True, fingerprint_variants=[{"fingerprint": "0" * 64, "iteration": 22}])
    with pytest.raises(verifier.Refusal, match="without their plan bodies"):
        verifier.check_plans(primary, plans)


def test_official_power_capture_cell_requires_plans_even_without_result_flag(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    path = FIXTURE.parent.parent / "sf1.0/tpch_sf1_duckdb_sql_20261206_064720_7fffccbc.json"
    manifest = canon(
        {
            "bundle_file": path.name,
            "bundle_hash": sha(path.read_bytes()),
            "companion_hashes": {},
            "manifest_version": "1.0",
            "producer": "ci",
            "funding": "unspecified",
            "result_source": "internal",
            "submitted_by": "maintainer",
        }
    )
    manifest_name = path.name.replace(".json", ".manifest.json")
    cell = verifier.Cell(
        "tpch--duckdb--sf1.0",
        {path.name: path.read_bytes(), manifest_name: manifest},
        {"tpch--duckdb--sf1.0.txt": b"tpch / duckdb / sf1.0\teligible\n"},
    )
    errors: list[str] = []
    assert json.loads(cell.files[path.name])["execution"].get("capture_plans") is not True
    verifier.collect_new_files([cell], errors, verifier.Git(world.repo), "main")
    assert any("no plans companion" in reason for reason in errors)


def test_cell_the_workflow_runs_without_capture_publishes_its_primary_alone(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.build()
    path = FIXTURE.parents[3] / "tpcdi/duckdb/sf5/tpcdi_sf5_duckdb_sql_20261208_155953_76f52b33.json"
    manifest_name = path.name.replace(".json", ".manifest.json")
    source = json.loads(path.read_bytes())

    def cell_with(capture_plans: bool) -> verifier.Cell:
        primary = json.loads(json.dumps(source))
        primary["execution"]["capture_plans"] = capture_plans
        data = canon(primary)
        manifest = canon(
            {
                "bundle_file": path.name,
                "bundle_hash": sha(data),
                "companion_hashes": {},
                "manifest_version": "1.0",
                "producer": "ci",
                "funding": "unspecified",
                "result_source": "internal",
                "submitted_by": "maintainer",
            }
        )
        return verifier.Cell(
            "tpcdi--duckdb--sf5",
            {path.name: data, manifest_name: manifest},
            {"tpcdi--duckdb--sf5.txt": b"tpcdi / duckdb / sf5\teligible\n"},
        )

    errors: list[str] = []
    verifier.collect_new_files([cell_with(False)], errors, verifier.Git(world.repo), "main")
    assert errors == []
    verifier.collect_new_files([cell_with(True)], errors, verifier.Git(world.repo), "main")
    assert any("no plans companion" in reason for reason in errors)


def test_only_official_and_explicitly_uncaptured_cells_may_omit_plans() -> None:
    workflow = (Path(verifier.__file__).resolve().parents[1] / verifier.SEED_WORKFLOW).read_bytes()
    cells = verifier._uncaptured_cells(workflow)
    assert ("tpcdi", "duckdb", "5") in cells
    assert ("tpch", "clickhouse-local", "1.0") in cells
    assert ("tpch", "duckdb", "0.01") not in cells
    assert ("tpch", "duckdb", "1.0") not in cells
    assert ("tpcds", "duckdb", "1") not in cells
    assert ("ssb", "duckdb", "0.01") not in cells


@pytest.mark.parametrize("change", ["none", "bytes", "wrapper", "trailer", "id", "digest", "missing", "inventory"])
def test_recut_requires_original_measurement_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    world = World(tmp_path)
    world.build()
    git = verifier.Git(world.repo)
    source = git.commit("main")
    suffix = "tpcdi--duckdb--sf5"
    recut = verifier.load_repo_module("scripts/seed_recut_source.py")
    artifacts = []
    for index, (kind, name, data) in enumerate(
        [
            ("status", f"{suffix}.txt", b"tpcdi / duckdb / sf5\teligible\n"),
            ("bundle", "seed.json", b"original"),
        ],
        1,
    ):
        path = tmp_path / f"{index}.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr(name, data)
        artifacts.append(
            {
                "name": f"seed-{kind}--{suffix}",
                "id": index,
                "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                "expired": False,
            }
        )
    monkeypatch.setattr(recut, "load_measurement_source", lambda *args: (source, artifacts))
    monkeypatch.setattr(recut, "measurement_commit", lambda *_: source)
    monkeypatch.setattr(
        recut, "gh_download", lambda repo: lambda i, target: target.write_bytes((tmp_path / f"{i}.zip").read_bytes())
    )
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_RUN_ID", "20")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setattr(
        recut, "source_run", lambda *_: {"status": "completed", "conclusion": "success", "run_attempt": 1}
    )
    dest = tmp_path / "recut"
    assert (
        recut.main(
            [
                "--repository",
                "o/r",
                "copy",
                "--source-run",
                "10",
                "--source-attempt",
                "1",
                "--cell",
                suffix,
                "--artifacts",
                json.dumps(artifacts),
                "--dest",
                str(dest),
            ]
        )
        == 0
    )
    status = verifier.read_flat_directory(dest / "status")
    bundle = verifier.read_flat_directory(dest / "bundle")
    if change == "bytes":
        bundle["seed.json"] = b"modified"
    elif change == "id":
        (tmp_path / "3.zip").write_bytes((tmp_path / "2.zip").read_bytes())
        artifacts[1]["id"] = 3
    elif change == "digest":
        artifacts[1]["digest"] = "sha256:" + "0" * 64
    elif change == "missing":
        del status[f"{suffix}.source.json"]
    elif change == "inventory":
        artifacts.append({**artifacts[0], "name": "seed-status--tpcdi--duckdb--sf3"})
    cell = verifier.Cell(suffix, bundle, status)
    wrapper = "21" if change == "wrapper" else "20"
    measurement = "11" if change == "trailer" else "10"
    if change == "none":
        assert verifier._verify_recut_source([cell], git, source, "o/r", wrapper, measurement) == source
    else:
        with pytest.raises(verifier.Refusal, match="re-cut .*differs|cannot verify"):
            verifier._verify_recut_source([cell], git, source, "o/r", wrapper, measurement)


@pytest.mark.parametrize("scenario", ["valid", "absent", "altered", "older-planless"])
def test_planned_recut_verifies_original_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    world = World(tmp_path)
    world.build(
        files_tweak=(lambda files: files.pop(NEW_PLANS)) if scenario == "older-planless" else None,
        older_producer=scenario == "older-planless",
    )
    source = world.old_producer if scenario == "older-planless" else world.first_pub
    recut = verifier.load_repo_module("scripts/seed_recut_source.py")
    artifacts = []
    archives = {}
    for i, directory in enumerate((world.state, world.cell), 1):
        path = tmp_path / f"{i}.zip"
        with ZipFile(path, "w") as archive:
            for member in directory.iterdir():
                data = member.read_bytes()
                if scenario == "altered" and member.name == NEW:
                    data += b" "
                archive.writestr(member.name, data)
        archives[i] = path.read_bytes()
        artifacts.append(
            {"name": directory.name, "id": i, "digest": "sha256:" + hashlib.sha256(archives[i]).hexdigest()}
        )
    monkeypatch.setattr(recut, "load_measurement_source", lambda *_: (source, artifacts))
    monkeypatch.setattr(recut, "measurement_commit", lambda *_: source)
    monkeypatch.setattr(recut, "gh_download", lambda _: lambda i, target: target.write_bytes(archives[i]))
    if scenario != "absent":
        (world.state / f"{SUFFIX}.source.json").write_bytes(recut.cell_receipt("20", "10", source, artifacts, SUFFIX))
    code, report = world.run("--repository", "o/r", "--wrapper-run", "20", "--measurement-run", "10")
    if scenario == "valid":
        assert code == 0, report
    elif scenario == "older-planless":
        assert code != 0 and "cannot establish plan capture requirements" in str(report)
    else:
        assert code != 0 and "re-cut differs" in str(report)


def test_partial_diagnostics_do_not_establish_query_coverage() -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans.update(queries={}, plans_captured=0, capture_failures=1, errors=[{"query_id": "1", "error": "timeout"}])
    with pytest.raises(verifier.Refusal, match="21 eligible queries"):
        verifier.check_plans(primary, plans)


def test_qualified_plan_entries_share_a_single_logical_query_count() -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    key, entry = next(iter(plans["queries"].items()))
    qid = verifier.normalize_query_id(key.partition("#")[0])
    row = next(
        row
        for row in primary["queries"]
        if verifier.normalize_query_id(row["id"]) == qid
        and row["iter"] == entry["iteration"]
        and row["run_type"] == entry["run_type"]
    )
    primary["queries"] = [{**row, "stream": 0}, {**row, "stream": 1}]
    plans.update(queries={f"Q{qid}#0": entry, f"{qid}#1": {**entry}}, plans_captured=1)
    verifier.check_plans(primary, plans)
    plans["plans_captured"] = 2
    with pytest.raises(verifier.Refusal, match="distinct queries"):
        verifier.check_plans(primary, plans)
    plans.update(queries={qid: entry}, plans_captured=1)
    with pytest.raises(verifier.Refusal, match="ambiguous"):
        verifier.check_plans(primary, plans)
    entry["stream_id"] = 0
    with pytest.raises(verifier.Refusal, match="in its key"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("value", [-1, "1", True, float("inf"), 10**400])
@pytest.mark.parametrize("text", [False, True])
def test_plan_capture_duration_is_a_finite_nonnegative_measurement(value: Any, text: bool) -> None:
    path = FIXTURE
    if text:
        path = POLARS_TEXT
    primary = json.loads(path.read_bytes())
    plans = json.loads(path.with_suffix(".plans.json").read_bytes())
    next(iter(plans["queries"].values()))["capture_time_ms"] = value
    with pytest.raises(verifier.Refusal, match="invalid capture duration"):
        verifier.check_plans(primary, plans)


def test_raw_text_cannot_claim_a_normalized_dag_fingerprint() -> None:
    path = POLARS_TEXT
    primary = json.loads(path.read_bytes())
    plans = json.loads(path.with_suffix(".plans.json").read_bytes())
    next(iter(plans["queries"].values()))["fingerprint_normalized"] = "0" * 64
    with pytest.raises(verifier.Refusal, match="unsupported text fingerprint"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("status", ["success", None])
def test_coverage_uses_the_public_loader_execution_status(status: str | None) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    key = next(iter(plans["queries"]))
    del plans["queries"][key]
    plans["plans_captured"] -= 1
    qid = verifier.normalize_query_id(key.partition("#")[0])
    for row in primary["queries"]:
        if verifier.normalize_query_id(row["id"]) == qid:
            row.pop("run_type", None)
            if status is None:
                row.pop("status", None)
            else:
                row["status"] = status
    with pytest.raises(verifier.Refusal, match="eligible queries"):
        verifier.check_plans(primary, plans)


def test_each_recorded_capture_failure_needs_its_own_execution_evidence() -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    key, entry = next(iter(plans["queries"].items()))
    qid = verifier.normalize_query_id(key.partition("#")[0])
    row = next(
        r
        for r in primary["queries"]
        if verifier.normalize_query_id(r["id"]) == qid
        and r["run_type"] == "measurement"
        and r["iter"] != entry["iteration"]
    )
    row["plan_capture_error"] = "timed out"
    with pytest.raises(verifier.Refusal, match="no corresponding companion diagnostic"):
        verifier.check_plans(primary, plans)
    plans.update(capture_failures=1, errors=[{"query_id": qid, "iteration": row["iter"], "error": "timed out"}])
    verifier.check_plans(primary, plans)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("fingerprint_version", 999, "fingerprint version"),
        ("fingerprint_version", 2.0, "fingerprint version"),
        ("estimated_cost", "2.7", "estimated cost"),
        ("estimated_cost", 10**400, "estimated cost"),
        ("estimated_rows", "4", "estimated row count"),
        ("estimated_rows", 4.5, "estimated row count"),
    ],
)
def test_a_valid_structural_hash_does_not_establish_dag_metadata(field: str, value: Any, reason: str) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    entry = next(iter(plans["queries"].values()))
    entry["plan"][field] = value
    if field == "fingerprint_version":
        entry[field] = value
    with pytest.raises(verifier.Refusal, match=reason):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("token", [b"1e400", b"-1e400", b"NaN", b"Infinity", b"-Infinity"])
def test_numeric_input_must_decode_to_a_finite_value(token: bytes) -> None:
    primary = json.loads(FIXTURE.read_bytes())
    primary["run"]["total_duration_ms"] = "duration-token"
    public_bytes = canon(primary).replace(b'"duration-token"', token)
    with pytest.raises(verifier.Refusal, match="not valid JSON"):
        verifier.json_object(public_bytes, "primary")
    assert verifier.json_object(b'{"n":1.5e2,"i":15}', "primary") == {"n": 150.0, "i": 15}


def test_companion_requires_the_effective_primary_schema_version() -> None:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    primary["result_schema_version"] = primary.pop("version")
    verifier.check_plans(primary, plans)
    del plans["version"]
    with pytest.raises(verifier.Refusal, match="plans version"):
        verifier.check_plans(primary, plans)


def test_regeneration_does_not_certify_an_explorer_duplicate(tmp_path: Path) -> None:
    name = FIXTURE.name.replace("20261206", "20261207")

    def replay(files: dict[str, bytes]) -> None:
        files.clear()
        files[name] = FIXTURE.read_bytes()
        files[name.removesuffix(".json") + ".plans.json"] = FIXTURE.with_suffix(".plans.json").read_bytes()

    world = World(tmp_path)
    world.build(reference_bundles=(*REFERENCE_BUNDLES, CELL_REL + FIXTURE.name), files_tweak=replay)
    assert "roles" not in failing(world, "Explorer skipped new primary")
