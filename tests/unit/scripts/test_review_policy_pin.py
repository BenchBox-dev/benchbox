from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / ".github" / "review.yml"
LOCK_PATH = ROOT / ".github" / "theseus-lock.json"

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.skipif(
        not (POLICY_PATH.exists() and LOCK_PATH.exists()),
        reason="the review policy and Theseus lock are not in this checkout (release tree)",
    ),
]

POLICY = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8")) if POLICY_PATH.exists() else {}
LOCK = json.loads(LOCK_PATH.read_text(encoding="utf-8")) if LOCK_PATH.exists() else {}
BUCKETS = ("trivial", "small", "medium", "large", "huge", "max")


def test_the_live_policy_enforces_and_posts_where_the_gate_reads() -> None:
    assert POLICY["version"] == 2
    assert POLICY["mode"] == "enforce"
    assert POLICY["findings_delivery"] == "review"
    assert POLICY["status_context"] == "review-verdict"
    assert POLICY["bot_login"] == "benchbox-review"


def test_the_gated_base_and_attesters_are_pinned() -> None:
    consumer = POLICY["consumer"]

    assert consumer["gated_base"] == ["develop", "release/*"]
    assert consumer["attesters"] == ["joeharris76"]
    assert consumer["soundness_manifest"] == ".github/soundness-paths.txt"
    assert consumer["inert_manifest"] == ".github/inert-paths.txt"


def test_the_promotion_block_names_only_the_locked_package_repository_gate_and_dependencies() -> None:
    promotion = POLICY["promotion"]

    assert promotion["package"] == LOCK["package"] == "theseus-reviewer"
    assert promotion["repository"] == LOCK["repository"] == "joeharris76/theseus"
    assert promotion["gate_login"] == "theseus-review"
    assert promotion["dependencies"] == {}
    assert set(promotion) == {"package", "repository", "gate_login", "dependencies"}


def test_the_policy_carries_no_theseus_owned_review_size_or_bootstrap_keys() -> None:
    assert "brief_max_bytes" not in POLICY
    assert not [key for key in POLICY["promotion"] if key.startswith("bootstrap_")]


def test_the_adopted_review_settings_are_pinned() -> None:
    classifier = POLICY["classifier"]

    assert POLICY["protocol"]["max_finding_rounds"] == 4
    assert "pre_existing" not in POLICY["protocol"]
    assert POLICY["brief"] == {"include_intent": True, "structured_findings": True, "suggestions": True}
    assert POLICY["dashboard_comment"] is True
    assert POLICY["check_run_mirror"] is True
    assert classifier["unavailable_bucket"] == "max"
    assert classifier["fallback"] == "decisions"
    assert classifier["fallback_min_bucket"] == "large"
    assert classifier["size_floor"]["min_lines"] == 1500
    assert not [pattern for pattern in classifier["size_floor"]["exclude"] if pattern.endswith((".py", ".sh"))]


def test_the_review_guidance_is_a_gate_path_and_a_soundness_path() -> None:
    guidance = ".github/review-guidance.md"
    manifest = (ROOT / ".github" / "soundness-paths.txt").read_text(encoding="utf-8").splitlines()

    assert (ROOT / guidance).is_file()
    assert guidance in POLICY["classifier"]["gate_paths"]
    assert f"file\t{guidance}" in manifest


def test_the_do_not_flag_list_never_names_a_gate_soundness_or_data_input() -> None:
    text = (ROOT / ".github" / "review-guidance.md").read_text(encoding="utf-8")
    exemptions = text.split("## Do not flag", 1)[1]
    manifest = (ROOT / ".github" / "soundness-paths.txt").read_text(encoding="utf-8").splitlines()
    soundness = [line.split("\t", 1)[1] for line in manifest if line.startswith(("file\t", "prefix\t"))]
    data = [pattern.rstrip("*") for pattern in POLICY["classifier"]["data_paths"] if not pattern.startswith("*")]
    inputs = (*POLICY["classifier"]["gate_paths"], *soundness, *data, "theseus-lock.json", "baseline")

    assert not [path for path in inputs if path in exemptions]


def test_live_reviewers_match_buckets_one_to_one() -> None:
    assert set(POLICY["reviewers"]) == set(BUCKETS)
    assert set(POLICY["buckets"]) == set(BUCKETS)
    for bucket in BUCKETS:
        assert POLICY["buckets"][bucket] in POLICY["reviewers"]
    for reviewer in POLICY["reviewers"].values():
        assert reviewer["harness"] == "omp"
        assert reviewer["enabled"] is True


def test_live_reviewers_inherit_the_role_effort_level() -> None:
    assert all(reviewer["effort"] == "" for reviewer in POLICY["reviewers"].values())


def test_every_enabled_chain_is_one_reviewer_and_the_attempt_budget_covers_it() -> None:
    chain = 1

    assert POLICY["max_attempts"] >= chain


def test_the_evidence_exemptions_keep_readmes_and_changelogs() -> None:
    exempt = POLICY["evidence"]["exempt_paths"]

    assert "README*.md" in exempt
    assert "CHANGELOG*.md" in exempt


def test_every_pinned_omp_build_names_a_platform_and_a_sha256() -> None:
    builds: dict[str, Any] = POLICY["omp"]["builds"]

    assert builds
    for name, build in builds.items():
        assert name.replace("-", "").isalnum()
        assert len(build["sha256"]) == 64 and set(build["sha256"]) <= set("0123456789abcdef")


def test_the_results_policy_reviewers_defer_to_is_itself_always_reviewed() -> None:
    policy = "docs/internal/adr/adr-results-policy.md"

    assert policy in (ROOT / ".github" / "review-guidance.md").read_text(encoding="utf-8")
    assert policy in POLICY["classifier"]["gate_paths"]
    assert (ROOT / policy).is_file()


def test_the_gate_paths_cover_the_theseus_wiring() -> None:
    gate_paths = POLICY["classifier"]["gate_paths"]

    for path in (
        ".github/oracle-reviewers.yml",
        ".github/oracle-omp-config.yml",
        "scripts/oracle_local_review.py",
        "_project/scripts/oracle_gateway_host.sh",
        ".github/theseus-lock.json",
        "_project/scripts/theseus_bootstrap.py",
        "scripts/theseus_cli.py",
        "scripts/theseus_release_check.py",
        "tests/unit/scripts/test_theseus_release_check.py",
        "tests/unit/scripts/test_review_gateway_host.py",
        "tests/unit/scripts/test_review_provider_diversity.py",
        "tests/fixtures/review_provider_diversity/omp_catalog_windows.json",
        "tests/integration/review/test_curated_capture_fixtures.py",
        "tests/fixtures/review_candidates/provenance.json",
        "_project/scripts/review_gateway_host.sh",
        "tests/unit/scripts/test_review_policy_pin.py",
    ):
        assert path in gate_paths


def test_the_pinned_engine_loads_the_adopted_policy(theseus_engine) -> None:
    import importlib

    policy = importlib.import_module("theseus_reviewer.policy").load_policy(POLICY_PATH)

    assert policy.protocol.max_finding_rounds == 4
    assert policy.protocol.pre_existing == "block"
    assert policy.brief.include_intent is True
    assert (policy.classifier.fallback, policy.classifier.fallback_min_bucket) == ("decisions", "large")
    assert policy.classifier.size_floor_min_lines == 1500
    assert ".github/review-guidance.md" in policy.classifier.gate_paths


def test_the_pinned_engine_recognises_the_review_named_revert_subject(theseus_engine) -> None:
    import importlib
    from datetime import UTC, datetime

    watch = importlib.import_module("theseus_reviewer.omp_watch")
    change = watch.PinChange(
        "a" * 40,
        datetime(2026, 11, 8, tzinfo=UTC),
        "revert(review): restore omp 18.13.3",
        watch.BOT_AUTHOR_EMAIL,
        "18.13.3",
        "18.16.0",
        "",
    )
    assert change.is_revert


def test_the_baseline_derived_path_names_the_summary_and_the_data_files() -> None:
    entries = {entry["name"]: entry for entry in POLICY["evidence"].get("derived_paths", [])}
    if not entries:
        pytest.skip("this policy declares no derived paths")
    entry = entries["fast-tier-baseline"]

    assert entry["summary"] == "tests/fixtures/fast_tier_baseline/SUMMARY.md"
    assert entry["files"] == [
        "tests/fixtures/fast_tier_baseline/manifest.json",
        "tests/fixtures/fast_tier_baseline/tests-[0-9][0-9].json",
    ]


def test_every_derived_path_is_attested_by_a_tooling_job_that_must_always_succeed() -> None:
    entries = POLICY["evidence"].get("derived_paths", [])
    if not entries:
        pytest.skip("this policy declares no derived paths")
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    tooling = jobs["tooling"]
    aggregate = next(step for step in tooling["steps"] if step.get("id") == "aggregate")

    for entry in entries:
        attesting = [job_id for job_id, job in jobs.items() if job.get("name") == entry["attested_by"]]
        assert attesting, f"no ci.yml job is named {entry['attested_by']!r}"
        for job_id in attesting:
            assert job_id in tooling["needs"], job_id
            assert f"--always {job_id} " in aggregate["run"], job_id


def _validated_additions() -> list[dict]:
    entries = POLICY["evidence"].get("validated_additions", [])
    if not entries:
        pytest.skip("this policy declares no validated additions")
    return entries


BUNDLE_DIR = "results-data/bundles/tpch/cedardb/sf1.0"
BUNDLE = "tpch_sf1_cedardb_sql_20261206_064641_a110d817"


@pytest.mark.parametrize(
    ("path", "omitted"),
    [
        (f"{BUNDLE_DIR}/{BUNDLE}.json", True),
        (f"{BUNDLE_DIR}/{BUNDLE}.plans.json", True),
        (f"{BUNDLE_DIR}/{BUNDLE}.override.json", False),
        (f"{BUNDLE_DIR}/{BUNDLE}.manifest.json", True),
        (f"{BUNDLE_DIR}/{BUNDLE}.tuning.json", False),
        (f"{BUNDLE_DIR}/{BUNDLE}.applied.json", False),
        (f"results-data/bundles/{BUNDLE}.json", False),
        (f"results-data/bundles/tpch/{BUNDLE}.json", False),
        (f"{BUNDLE_DIR}/extra/{BUNDLE}.json", False),
        ("results-data/corpus-inventory.json", False),
        (f"results-data/bundles/vendor/cedardb/sf1.0/{BUNDLE}.json", False),
        (f"results-data/bundles/tpch/cedardb/vendor/{BUNDLE}.json", False),
        (f"results-data/bundles/tpch/cedardb/vendor/{BUNDLE}.manifest.json", False),
        (f"results-data/bundles/duckdb-version-matrix/duckdb/sf1.0/{BUNDLE}.json", False),
        (f"results-data/bundles/ssb/datafusion/sf0.01/{BUNDLE}.json", True),
        (f"results-data/bundles/tpcds/duckdb/sf1.0/{BUNDLE}.json", True),
        (f"results-data/bundles/tpcdi/duckdb/sf1.0/{BUNDLE}.plans.json", True),
        (f"results-data/bundles/clickbench/duckdb/sf10/{BUNDLE}.json", True),
        (f"results-data/bundles/tsbs_devops/duckdb/sf1.0/{BUNDLE}.manifest.json", True),
        (f"results-data/bundles/vendor/tpch/sf1.0/{BUNDLE}.json", False),
        (f"results-data/bundles/vendor/duckdb/sf1.0/{BUNDLE}.json", False),
        (f"results-data/bundles/polars-version-matrix/duckdb/sf1.0/{BUNDLE}.json", False),
        ("publication/ledger-seed.json", False),
        ("results-data/compliance-classes.json", False),
    ],
)
def test_validated_additions_leave_out_only_bundles_and_plans_at_benchmark_platform_scale_depth(
    theseus_engine, path: str, omitted: bool
) -> None:
    import importlib

    glob_match = importlib.import_module("theseus_reviewer.globs").glob_match
    matched = any(glob_match(path, glob) for entry in _validated_additions() for glob in entry["added"])

    assert matched is omitted


def _file_diff(path: str, added: bool) -> str:
    if added:
        return f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..1111111\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+{{}}\n"
    return f'diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{{}}\n+{{"n": 1}}\n'


def _bundle_change(engine_modules: dict[str, Any], bundle: str, change: str) -> tuple[Any, Any, str]:
    classifier, protocol = engine_modules["classifier"], engine_modules["protocol"]
    if change == "added":
        return (
            classifier.ChangedFile(bundle, None, 1, 0, status="added"),
            protocol.FileState(bundle, bundle, "000000", "100644", "0" * 7, "1" * 7),
            _file_diff(bundle, True),
        )
    if change == "modified":
        return (
            classifier.ChangedFile(bundle, None, 1, 1, status="modified"),
            protocol.FileState(bundle, bundle, "100644", "100644", "1" * 7, "2" * 7),
            _file_diff(bundle, False),
        )
    old = bundle.replace("_a110d817", "_b220e928")
    return (
        classifier.ChangedFile(bundle, old, 0, 0, status="renamed"),
        protocol.FileState(old, bundle, "100644", "100644", "1" * 7, "1" * 7),
        f"diff --git a/{old} b/{bundle}\nsimilarity index 100%\nrename from {old}\nrename to {bundle}\n",
    )


def _seed_eligibility(engine_modules: dict[str, Any], bundle: str, change: str = "added") -> list[Any]:
    classifier, derived, protocol, policy_module = (
        engine_modules[name] for name in ("classifier", "derived", "protocol", "policy")
    )
    policy = policy_module.load_policy(POLICY_PATH)
    entries = policy.evidence.validated_additions
    reviewed = [*entries[0].reviewed, *entries[0].derived]
    files = [classifier.ChangedFile(path, None, 1, 1, status="modified") for path in reviewed]
    states = [protocol.FileState(path, path, "100644", "100644", "1" * 7, "2" * 7) for path in reviewed]
    bundle_file, bundle_state, bundle_diff = _bundle_change(engine_modules, bundle, change)
    files.append(bundle_file)
    states.append(bundle_state)
    full_diff = "".join(_file_diff(path, False) for path in reviewed) + bundle_diff
    classified = (*policy.classifier.gate_paths, *policy.classifier.logic_paths, *policy.classifier.data_paths)

    return derived.assess_validated(
        entries, files, states, full_diff, lambda path: bool(classifier.matching([path], classified))
    )


def test_the_engine_leaves_out_a_seed_bundle_but_reads_a_vendor_bundle_in_full(theseus_engine) -> None:
    import importlib

    modules = {
        name: importlib.import_module(f"theseus_reviewer.{name}")
        for name in ("classifier", "derived", "protocol", "policy")
    }
    seed = _seed_eligibility(modules, f"{BUNDLE_DIR}/{BUNDLE}.json")
    vendor = _seed_eligibility(modules, f"results-data/bundles/vendor/cedardb/sf1.0/{BUNDLE}.json")

    assert [candidate.paths for candidate in seed] == [
        (f"{BUNDLE_DIR}/{BUNDLE}.json", "results-data/corpus-inventory.json")
    ]
    assert vendor == []


@pytest.mark.parametrize("change", ["modified", "renamed"])
def test_the_engine_reads_a_changed_seed_bundle_in_full(theseus_engine, change: str) -> None:
    import importlib

    modules = {
        name: importlib.import_module(f"theseus_reviewer.{name}")
        for name in ("classifier", "derived", "protocol", "policy")
    }

    assert _seed_eligibility(modules, f"{BUNDLE_DIR}/{BUNDLE}.json", change) == []


def test_the_code_that_attests_derived_paths_is_a_gate_path() -> None:
    if not POLICY["evidence"].get("derived_paths", []):
        pytest.skip("this policy declares no derived paths")
    gate_paths = POLICY["classifier"]["gate_paths"]

    for path in (
        "scripts/build_fast_duration_baseline.py",
        "scripts/ci_unit_result.py",
        "tests/unit/workflows/test_ci_reproduce_fast_baseline.py",
    ):
        assert path in gate_paths


def test_the_code_that_attests_validated_additions_is_a_gate_path() -> None:
    _validated_additions()
    gate_paths = POLICY["classifier"]["gate_paths"]

    for path in (
        ".github/workflows/verify-seed-intake.yml",
        ".github/workflows/seed-corpus.yml",
        "scripts/seed_addition_guard.py",
        "scripts/vendor_condition_corpus_report.py",
        "scripts/verify_seed_intake.py",
        "tests/unit/scripts/test_seed_addition_guard.py",
        "benchbox/core/tpcdi/ci_cells.py",
        "scripts/tpcdi/compare_cross_engine.py",
        ".github/actions/tpcdi-engine/action.yml",
    ):
        assert path in gate_paths


def test_the_inventory_is_attested_and_the_ledger_seed_and_outcome_snapshot_stay_reviewed() -> None:
    entry = _validated_additions()[0]

    assert entry["derived"] == ["results-data/corpus-inventory.json"]
    assert entry["reviewed"] == ["results-data/compliance-classes.json", "publication/ledger-seed.json"]
    assert entry["attested_by"] == "results-data"


def test_no_validated_addition_glob_names_the_vendor_subtree_or_a_recursive_match() -> None:
    globs = [glob for entry in _validated_additions() for glob in entry["added"]]

    assert globs
    assert not [glob for glob in globs if "vendor" in glob or "**" in glob or glob.split("/")[2] == "*"]
    assert all(glob.split("/")[4] == "sf*" for glob in globs)
