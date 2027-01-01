from __future__ import annotations

import functools
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import release_probe_graph, release_reuse_uat_evidence as reuse, trunk_uat

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
TRUNK_UAT = WORKFLOWS / "trunk-uat.yml"
RELEASE = WORKFLOWS / "release-v2.yml"
STAGES = ("uat-stage1", "uat-stage2", "uat-stage3")
UPLOAD = "actions/upload-artifact@"


@functools.cache
def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _jobs(path: Path = TRUNK_UAT) -> dict:
    return _load(path)["jobs"]


def _uploads(job: dict) -> list[dict]:
    return [step for step in job.get("steps", []) if str(step.get("uses", "")).startswith(UPLOAD)]


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def test_runs_on_the_twice_weekly_schedule_and_on_dispatch_only():
    triggers = _load(TRUNK_UAT)[True]
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "0 17 * * 1,4"}]


def test_report_job_guards_schedule_only_and_scopes_issue_write_permission():
    jobs = _jobs()
    report = jobs["report"]
    assert "github.event_name == 'schedule'" in report["if"]
    assert "needs.plan" not in report["if"]
    assert set(report["needs"]) == set(jobs) - {"report"}
    assert report["permissions"] == {"actions": "read", "contents": "read", "issues": "write"}
    issue_writers = {name for name, job in jobs.items() if (job.get("permissions") or {}).get("issues")}
    assert issue_writers == {"report"}


def test_runs_never_overlap_and_a_queued_run_never_cancels_a_running_one():
    concurrency = _load(TRUNK_UAT)["concurrency"]
    assert concurrency == {"group": "trunk-uat", "cancel-in-progress": False}


def test_skip_path_set_covers_every_input_the_release_reuse_guards():
    assert set(reuse.GUARDED_TREES) <= set(trunk_uat.SKIP_PATHS)
    assert {"benchbox", "uv.lock", ".github/workflows/trunk-uat.yml", reuse.WORKFLOW_PATH} <= set(trunk_uat.SKIP_PATHS)


@pytest.mark.parametrize("stage", STAGES)
def test_shard_matrix_and_stage_definition_match_release_v2(stage):
    trunk, release = _jobs()[stage], _jobs(RELEASE)[stage]
    assert trunk["strategy"] == release["strategy"]
    assert trunk["timeout-minutes"] == release["timeout-minutes"]
    assert trunk["runs-on"] == release["runs-on"]
    run_step = next(step for step in trunk["steps"] if step.get("name", "").startswith("Run the stage"))
    release_step = next(step for step in release["steps"] if step.get("name", "").startswith("Run the stage"))
    assert run_step["env"] == release_step["env"]
    assert run_step["run"] == release_step["run"]
    assert run_step["timeout-minutes"] == release_step["timeout-minutes"]


def test_workflow_level_env_matches_release_v2():
    assert _load(TRUNK_UAT)["env"] == _load(RELEASE)["env"]


@pytest.mark.parametrize("stage", STAGES)
def test_every_shard_job_runs_the_admitted_trunk_distribution_of_the_selected_commit(stage):
    job = _jobs()[stage]
    assert job["needs"] == ["plan", "admit", "bts-cache", "images"]
    assert "needs.admit.result == 'success'" in job["if"]
    assert "!cancelled()" in job["if"]
    checkout = job["steps"][0]
    assert checkout["with"]["ref"] == "${{ needs.plan.outputs.source_sha }}"
    prepare = next(step for step in job["steps"] if step.get("uses") == "./.github/actions/release-uat-env")
    assert prepare["with"] == {
        "tag": "${{ needs.admit.outputs.tag }}",
        "head-sha": "${{ needs.plan.outputs.source_sha }}",
    }


def test_the_workflow_reuses_the_release_harness_and_never_rebuilds_the_distribution():
    text = TRUNK_UAT.read_text(encoding="utf-8")
    assert "make uat-gate-check" in text
    assert text.count("make uat-sweep") == 3
    for build_command in ("uv build", "python -m build", "hatch build", "setup.py sdist", "bdist_wheel"):
        assert build_command not in text
    release_configs = set(re.findall(r"tests/uat/configs/release-gate-[\w-]+\.yaml", RELEASE.read_text("utf-8")))
    assert set(re.findall(r"tests/uat/configs/release-gate-[\w-]+\.yaml", text)) == release_configs
    for config in release_configs:
        assert (ROOT / config).is_file()


def test_evidence_names_include_the_source_sha_survive_a_partial_rerun_and_are_kept_ninety_days():
    jobs = _jobs()
    uploads = [(name, step) for name, job in jobs.items() for step in _uploads(job)]
    evidence = [(name, step) for name, step in uploads if not step["with"]["name"].startswith("admitted-")]
    assert {name for name, _ in evidence} == {*STAGES, "gate", "record"}
    for _, step in evidence:
        assert "${{ needs.plan.outputs.source_sha }}" in step["with"]["name"]
        assert step["with"]["retention-days"] == 90
        assert step["with"]["overwrite"] is True
    prefixes = {re.sub(r"\$\{\{.*?\}\}", "", step["with"]["name"]) for _, step in evidence}
    assert any(prefix.startswith(trunk_uat.RECORD_PREFIX) for prefix in prefixes)


def test_the_admitted_distribution_outlives_the_evidence_it_verifies():
    (upload,) = _uploads(_jobs()["admit"])
    assert upload["with"]["retention-days"] == 90
    assert upload["with"]["overwrite"] is True


def test_the_plan_job_installs_what_the_evidence_verification_imports():
    plan = _jobs()["plan"]
    commands = [step.get("run", "") for step in plan["steps"]]
    install = next(index for index, text in enumerate(commands) if "uv sync --locked" in text)
    decide = next(index for index, text in enumerate(commands) if "scripts/trunk_uat.py plan" in text)
    assert install < decide
    assert commands[decide].count("uv run --no-sync -- python ") == 1
    assert plan["steps"][decide]["env"]["PYTHONPATH"] == "${{ github.workspace }}"


def test_a_skipped_or_deferred_run_stops_after_the_plan_job():
    jobs = _jobs()
    assert jobs["admit"]["needs"] == "plan"
    assert jobs["admit"]["if"] == "${{ needs.plan.outputs.action == 'run' }}"
    for stage in STAGES:
        assert "needs.admit.result == 'success'" in jobs[stage]["if"]
    assert "needs.plan.outputs.action == 'run'" in jobs["record"]["if"]
    plan_commands = "\n".join(step.get("run", "") for step in jobs["plan"]["steps"])
    assert "scripts/trunk_uat.py plan" in plan_commands
    assert "make " not in plan_commands
    assert jobs["plan"]["timeout-minutes"] <= 30


def test_the_record_job_runs_after_cancellation_and_reports_every_upstream_result():
    record = _jobs()["record"]
    assert record["if"].startswith("${{ always()")
    assert set(record["needs"]) == {"plan", "admit", "images", *STAGES, "gate"}
    command = _step(record, "Record the run and append per-cell history")["run"]
    for name in ("admit", "images", *STAGES, "gate"):
        assert f'--job-result "{name}=$' in command
    assert _step(record, "Record the run and append per-cell history")["if"] == "always()"


def test_no_shard_starts_unless_the_release_gate_images_build():
    jobs = _jobs()
    assert jobs["images"]["uses"] == "./.github/workflows/uat-images.yml"
    for stage in STAGES:
        assert "images" in jobs[stage]["needs"]
        assert "needs.images.result == 'success'" in jobs[stage]["if"]
    steps = _jobs(WORKFLOWS / "uat-images.yml")["build"]["steps"]
    prepare = next(i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/release-uat-env")
    build = next(i for i, step in enumerate(steps) if "tests.uat._cli build-images" in step.get("run", ""))
    assert prepare < build


def test_an_early_check_run_can_never_be_read_as_release_evidence():
    early = WORKFLOWS / "uat-early-checks.yml"
    assert early.name not in {trunk_uat.WORKFLOW_FILE, reuse.TRUNK_WORKFLOW_FILE}
    assert set(_load(early)[True]) == {"workflow_dispatch"}
    names = [step["with"]["name"] for job in _jobs(early).values() for step in _uploads(job)]
    assert names
    for name in names:
        concrete = re.sub(r"\$\{\{.*?\}\}", "a" * 40, name)
        assert reuse.TRUNK_EXECUTED_ARTIFACT.match(concrete) is None
        assert trunk_uat.RECORD_NAME.fullmatch(concrete) is None


def test_the_gate_job_checks_every_shard_and_requires_each_stage_to_succeed():
    gate = _jobs()["gate"]
    assert set(gate["needs"]) == {"plan", "admit", *STAGES}
    commands = "\n".join(step.get("run", "") for step in gate["steps"])
    assert commands.index("scripts/release_uat_evidence_check.py") < commands.index("make uat-gate-check")
    assert '--tag "trunk-$SOURCE_SHA"' in commands
    assert "make uat-gate-check" in commands
    assert 'DIST_DIGEST="$(sha256sum "$RELEASE_DIST_DIGEST_FILE" | cut -d\' \' -f1)"' in commands
    require = _step(gate, "Require every shard job to have succeeded")
    assert require["if"] == "always()"
    assert '!= "success"' in require["run"]


def test_admission_installs_the_hash_pinned_requirements_before_verifying_the_distribution():
    admit = _jobs()["admit"]
    commands = [step.get("run", "") for step in admit["steps"]]
    install = next(index for index, text in enumerate(commands) if "--require-hashes" in text)
    verify = next(index for index, text in enumerate(commands) if "scripts/trunk_uat.py admit" in text)
    assert install < verify
    assert "scripts/release_requirements.txt" in commands[install]


def test_every_checkout_is_pinned_to_the_same_action_as_release_v2():
    def pins(path: Path) -> set[str]:
        return set(re.findall(r"actions/checkout@([0-9a-f]{40})", path.read_text(encoding="utf-8")))

    assert pins(TRUNK_UAT) == pins(RELEASE)
    assert len(pins(TRUNK_UAT)) == 1


def test_the_job_names_the_reuse_decision_requires_in_the_latest_attempt_match_the_workflow():
    jobs = _jobs()
    assert jobs["gate"]["name"] == reuse.TRUNK_GATE_JOB
    assert jobs["record"]["name"] == reuse.TRUNK_RECORD_JOB
    for number, stage in enumerate(STAGES, start=1):
        sample = jobs[stage]["name"].replace("${{ matrix.shard }}", "shard")
        match = reuse.TRUNK_STAGE_JOB.fullmatch(sample)
        assert match is not None and match.group(1) == str(number)


def test_evidence_artifact_names_are_recognised_as_executed_cells_by_the_reuse_decision():
    sha = "a" * 40
    jobs = _jobs()
    names = [step["with"]["name"] for job in jobs.values() for step in _uploads(job)]
    evidence = [name.replace("${{ needs.plan.outputs.source_sha }}", sha) for name in names]
    evidence = [name.replace("${{ matrix.shard }}", "shard") for name in evidence if not name.startswith("admitted-")]
    assert evidence
    for name in evidence:
        match = reuse.TRUNK_EXECUTED_ARTIFACT.match(name)
        assert match is not None and match.group(1) == sha


def _cache_steps(job: dict) -> list[dict]:
    return [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/cache/")]


@pytest.mark.parametrize("stage", STAGES)
def test_every_stage_survives_a_failed_cache_job_and_restores_the_archives_before_hiding_the_checkout(stage):
    job = _jobs()[stage]
    assert "bts-cache" not in job["if"]
    names = [step.get("name", "") for step in job["steps"]]
    restore = names.index("Restore the pinned BTS archives")
    assert restore < names.index("Prepare the admitted distribution")
    assert job["steps"][restore]["uses"].startswith("actions/cache/restore@")
    assert job["steps"][restore]["continue-on-error"] is True
    assert "downloader_specs.yaml" in job["steps"][restore]["with"]["key"]
    assert "BENCHBOX_BTS_ZIP_CACHE_DIR" in _step(job, "Point the sweep at the BTS archive cache")["run"]
    advertised = _step(job, "Restore the advertised BTS archives")
    assert job["steps"].index(advertised) < restore
    assert advertised["with"] == {"path": "${{ runner.temp }}/bts-zips", "key": "${{ needs.bts-cache.outputs.key }}"}
    for shard, key, hit, use_advertised, use_fallback in (
        ("other", "verified", "true", True, False),
        ("other", "verified", "", True, True),
        ("other", "", "", False, True),
        ("cedardb", "verified", "", False, False),
    ):
        context = {
            "matrix": {"shard": shard},
            "needs": {"bts-cache": {"outputs": {"key": key}}},
            "steps": {"advertised": {"outputs": {"cache-hit": hit}}},
        }
        assert release_probe_graph.evaluate(advertised["if"], context) is use_advertised
        assert release_probe_graph.evaluate(job["steps"][restore]["if"], context) is use_fallback


@pytest.mark.parametrize("workflow", [TRUNK_UAT, RELEASE])
def test_cedardb_verifies_restored_archives_before_the_timed_sweep(workflow):
    job = _jobs(workflow)["uat-stage2"]
    steps = job["steps"]
    restore = _step(job, "Restore the verified CedarDB archives")
    prepare = _step(job, "Prepare the admitted distribution")
    verify = _step(job, "Verify the CedarDB FlightData archive cache")
    sweep = next(step for step in steps if "make uat-sweep" in step.get("run", ""))
    assert steps.index(restore) < steps.index(prepare) < steps.index(verify) < steps.index(sweep)
    assert restore["with"] == {
        "key": "${{ needs.bts-cache.outputs.key }}",
        "path": "${{ runner.temp }}/bts-zips",
        "fail-on-cache-miss": True,
    }
    assert restore["if"] == verify["if"] == "matrix.shard == 'cedardb'"
    assert "prefetch_pinned_zips(rounds=0)" in verify["run"]
    assert not verify.get("continue-on-error")
    cache_job = _jobs(workflow)["bts-cache"]
    assert cache_job["uses"] == "./.github/workflows/uat-bts-cache.yml"
    extra = {"run-scoped-key": True} if workflow == RELEASE else {}
    assert cache_job["with"] == {**prepare["with"], **extra}
    assert job["if"].startswith(cache_job["if"].removesuffix(" }}"))
    assert "bts-cache" in job["needs"]
    if workflow == RELEASE:
        assert verify["env"]["BENCHBOX_BTS_ZIP_CACHE_DIR"] == restore["with"]["path"]
        assert 'echo "BENCHBOX_BTS_ZIP_CACHE_DIR=$BENCHBOX_BTS_ZIP_CACHE_DIR" >> "$GITHUB_ENV"' in verify["run"]


def test_the_cache_job_computes_its_key_before_the_checkout_is_hidden_and_stages_restore_the_same_key():
    jobs = _jobs()
    cache_job = _jobs(WORKFLOWS / "uat-bts-cache.yml")["prepare"]
    assert cache_job["steps"][0]["with"]["ref"] == "${{ inputs.head-sha }}"
    assert _step(cache_job, "Prepare the admitted distribution")["with"] == {
        "tag": "${{ inputs.tag }}",
        "head-sha": "${{ inputs.head-sha }}",
    }
    names = [step.get("name", "") for step in cache_job["steps"]]
    assert names.index("Name the cache key") < names.index("Prepare the admitted distribution")
    assert "hashFiles(" in _step(cache_job, "Name the cache key")["run"]
    save = _step(cache_job, "Save the pinned BTS archives")
    assert save["with"]["key"] == "${{ steps.complete.outputs.key }}"
    stage_key = _step(jobs["uat-stage1"], "Restore the pinned BTS archives")["with"]["key"]
    assert "key=" + stage_key in _step(cache_job, "Name the cache key")["run"]
    confirm = _step(cache_job, "Confirm the saved archives are available to the shards")
    assert confirm["with"] == {**save["with"], "lookup-only": True, "fail-on-cache-miss": True}


@pytest.mark.parametrize(
    ("matched", "intact", "seed_status", "selected", "fill"),
    [
        ("", False, "skipped", "base-verified-456", True),
        ("", False, "success", "base-verified-456", False),
        ("", False, "failure", "base-verified-456", True),
        ("base-verified-123", False, "failure", "base-verified-456", True),
        ("base-verified-123", False, "success", "base-verified-456", False),
        ("base-verified-123", True, "skipped", "base-verified-123", False),
    ],
)
@pytest.mark.parametrize("direct_release", [False, True])
def test_only_complete_verified_caches_are_reused_without_refilling(
    matched, intact, seed_status, selected, fill, direct_release
):
    job = _jobs(WORKFLOWS / "uat-bts-cache.yml")["prepare"]
    steps = {
        "key": {"outputs": {"key": "base"}},
        "lookup": {"outputs": {"cache-matched-key": matched, "cache-primary-key": "base-verified-456"}},
    }
    steps["verify-seed"] = {"outcome": seed_status}
    context = {"steps": steps, "inputs": {"run-scoped-key": direct_release}}
    if direct_release:
        selected = "base-verified-456"
    steps["verify"] = {"outcome": "success" if intact else "failure"}
    complete = release_probe_graph.evaluate_template(_step(job, "Select the complete cache key")["env"]["KEY"], context)
    assert complete == selected
    steps["complete"] = {"outputs": {"key": complete}}
    assert release_probe_graph.evaluate(_step(job, "Download the pinned BTS archives")["if"], context) is fill
    recover = _step(job, "Recover partial progress before filling missing archives")
    seed = _step(job, "Restore the exact pinned seed before partial progress")
    assert job["steps"].index(seed) < job["steps"].index(recover)
    assert "restore-keys" not in seed["with"]
    assert release_probe_graph.evaluate(seed["if"], context) is not intact
    assert release_probe_graph.evaluate(recover["if"], context) is fill
    save = _step(job, "Save the pinned BTS archives")
    assert release_probe_graph.evaluate(save["if"], context) is (matched != selected)
    steps["confirm"] = {"outputs": {"cache-hit": "true"}}
    assert release_probe_graph.evaluate_template(job["outputs"]["key"], context) == selected
    steps["confirm"]["outputs"]["cache-hit"] = ""
    assert release_probe_graph.evaluate_template(job["outputs"]["key"], context) == ""


@pytest.mark.skipif(sys.platform != "linux", reason="The hosted cache action extracts archives with GNU tar on Ubuntu")
@pytest.mark.parametrize(
    "step_name",
    [
        "Restore the exact pinned seed before partial progress",
        "Recover partial progress before filling missing archives",
    ],
)
def test_recovery_restores_a_missing_month_without_overwriting_a_verified_one(tmp_path, step_name):
    step = _step(_jobs(WORKFLOWS / "uat-bts-cache.yml")["prepare"], step_name)
    source, cache = tmp_path / "snapshot", tmp_path / "cache"
    source.mkdir()
    cache.mkdir()
    (source / "a.zip").write_bytes(b"damaged")
    (source / "b.zip").write_bytes(b"month b")
    (cache / "a.zip").write_bytes(b"verified month a")
    archive = tmp_path / "cache.tar"
    subprocess.run(["tar", "-cf", archive, "a.zip", "b.zip"], cwd=source, check=True)
    subprocess.run(["tar", "-xf", archive], cwd=cache, env={**os.environ, **step["env"]}, check=True)
    assert (cache / "a.zip").read_bytes() == b"verified month a"
    assert (cache / "b.zip").read_bytes() == b"month b"


def test_a_failed_download_still_saves_its_partial_progress_under_a_prefix_later_runs_restore():
    cache_job = _jobs(WORKFLOWS / "uat-bts-cache.yml")["prepare"]
    fill = _step(cache_job, "Download the pinned BTS archives")
    assert fill["id"] == "fill"
    assert fill["timeout-minutes"] < cache_job["timeout-minutes"]
    partial = _step(cache_job, "Save the partial BTS archives")
    assert partial["if"] == "${{ !cancelled() && steps.fill.outcome == 'failure' }}"
    lookup = _step(cache_job, "Look up the pinned BTS archives")
    assert lookup["with"]["restore-keys"] == "${{ steps.key.outputs.key }}-verified-"
    assert partial["with"]["key"].startswith("${{ steps.key.outputs.key }}-partial-")


def test_the_seed_workflow_fills_and_saves_the_cache_the_trunk_uat_stages_restore():
    seed = _load(WORKFLOWS / "bts-cache-seed.yml")
    assert set(seed[True]) == {"workflow_dispatch"}
    steps = seed["jobs"]["seed"]["steps"]
    by_name = {step.get("name"): step for step in steps}
    cache_job = _jobs(WORKFLOWS / "uat-bts-cache.yml")["prepare"]
    assert by_name["Name the cache key"]["run"] == _step(cache_job, "Name the cache key")["run"]
    assert by_name["Save the pinned BTS archives"]["with"]["key"] == "${{ steps.key.outputs.key }}"
    assert by_name["Save the partial BTS archives"]["if"] == "${{ !cancelled() && steps.fill.outcome == 'failure' }}"
    assert by_name["Download the pinned BTS archives"]["timeout-minutes"] < seed["jobs"]["seed"]["timeout-minutes"]
    assert "benchbox.core.flightdata.prefetch" in by_name["Download the pinned BTS archives"]["run"]
