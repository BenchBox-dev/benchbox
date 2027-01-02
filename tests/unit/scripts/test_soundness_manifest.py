from __future__ import annotations

import fnmatch
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = ROOT / "_project/scripts/soundness_paths.py"
MANIFEST_PATH = ROOT / ".github" / "soundness-paths.txt"

if SCRIPT_PATH.exists():
    spec = importlib.util.spec_from_file_location("soundness_paths_live_manifest_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    soundness = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = soundness
    spec.loader.exec_module(soundness)
    MATCHER = soundness.Matcher(soundness.load_rules(MANIFEST_PATH))

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.skipif(not SCRIPT_PATH.exists(), reason="_project scripts are not in this checkout (release tree)"),
]


@pytest.mark.parametrize(
    "path",
    [
        "benchbox/core/tpchavoc/validation.py",
        "benchbox/core/validation/engines.py",
        "benchbox/utils/data_validation.py",
        "benchbox/core/tpchavoc/dataframe_equivalence.py",
        "benchbox/core/tpchavoc/equivalence.py",
        "benchbox/core/results/result_digest.py",
        "_project/scripts/regenerate_correctness_gate_digests.py",
        "benchbox/core/dataframe/query_validation.py",
        "benchbox/core/datavault/validation_specs.yaml",
        "benchbox/core/validation/cross_platform.py",
        "benchbox/core/validation/query_validation.py",
        "benchbox/core/validation/data.py",
        "benchbox/platforms/base/validation.py",
        "benchbox/core/tpc_validation.py",
        "_project/scripts/build_joinorder_data.py",
        "_project/joinorder/reference_cardinalities.json",
        "_project/joinorder/tiny_reference_cardinalities.json",
        "_sources/tpc-h/dbgen/answers/q1.out",
        "_sources/tpc-ds/answer_sets/1.ans",
        "benchbox/core/results/validation.py",
        "benchbox/core/equivalence/cross_surface.py",
        "benchbox/core/equivalence/nested/module.py",
        "benchbox/core/query_plans/parsers/spark.py",
        r"benchbox\core\query_plans\parsers\spark.py",
        "benchbox/core/expected_results/loader.py",
        "benchbox/core/expected_results/registry.py",
        "benchbox/core/expected_results/reference_digests/tpch_value_digests_sf1.json",
        "benchbox/platforms/base/result_capture.py",
        "benchbox/platforms/base/tuning_trust.py",
        "benchbox/core/tuning/introspection.py",
        "benchbox/core/tuning/applied_ledger.py",
        "benchbox/core/tuning/capability_registry.py",
        "benchbox/core/tuning/metadata.py",
        "benchbox/core/tuning/reconciliation.py",
        "benchbox/platforms/duckdb_introspection.py",
        "benchbox/platforms/snowflake_introspection.py",
        "benchbox/platforms/clickhouse/introspection.py",
        "benchbox/sql_compat/resolver.py",
        "benchbox/sql_compat/decision.py",
        "benchbox/sql_compat/rules/_registration.py",
        "_project/scripts/theseus_bootstrap.py",
        "scripts/theseus_cli.py",
        "scripts/pr_open_rest.py",
        "scripts/check_pr_attribution.py",
        ".github/theseus-lock.json",
        ".github/workflows/review-gate.yml",
        "tests/unit/scripts/test_theseus_lock.py",
        ".github/workflows/review-request.yml",
        ".github/workflows/review-verdict.yml",
        "benchbox/core/results/anonymization.py",
        "benchbox/core/results/anonymization_specs.yaml",
        "benchbox/core/results/provenance.py",
        "benchbox/core/results/status.py",
        "benchbox/core/results/query_status.py",
        "benchbox/validation/bundle.py",
        "benchbox/core/publishing/admission.py",
        "benchbox/core/publishing/bundle_publisher.py",
        "_project/scripts/explorer_pipeline/models.py",
        "_project/scripts/explorer_pipeline/pipeline.py",
        "_project/scripts/explorer_pipeline/ranking.py",
        "_project/scripts/explorer_pipeline/transformer.py",
        "_project/scripts/explorer_pipeline/corpus_outcome.py",
        "_project/scripts/explorer_pipeline/medians.py",
        "_project/scripts/explorer_pipeline/duckdb_builder.py",
        "_project/scripts/explorer_pipeline/compare_math.py",
        "_project/scripts/explorer_pipeline/browser_fixtures.py",
        "_project/scripts/results_explorer_snapshot_invariants.py",
        "benchbox/core/results/canonical_json.py",
        "benchbox/core/results/schema_policy.py",
        "benchbox/core/results/corpus_rule_data.json",
        "benchbox/utils/datagen_contract_registry.py",
        "benchbox/utils/datagen_contract_registry.json",
        "benchbox/utils/datagen_frozen_history.py",
        "scripts/generate_corpus_rule_data.py",
        "scripts/corpus_compliance_snapshot.py",
        "results-data/compliance-classes.json",
        "benchbox/core/results/corpus_rule.py",
        "benchbox/core/results/corpus_score.py",
        "benchbox/core/results/comparison_identity.py",
        "benchbox/core/results/comparison_identity.json",
        "benchbox/core/results/result_outcome.py",
        "benchbox/core/results/submit_classification.py",
        "scripts/corpus_outcome_probe.py",
        "_project/scripts/explorer_publish.py",
        "scripts/generate_corpus_inventory.py",
        "scripts/validate_submission.py",
        "scripts/site_inputs.py",
        "scripts/docs_history_filter.py",
        "scripts/check_docs_ownership.py",
        "quality/docs-ownership.json",
        "make/site-inputs.mk",
        "_project/scripts/soundness_merge_digest.py",
        ".github/workflows/soundness-merge-digest.yml",
        "results-data/bundles/tpch/duckdb/sf1.override.json",
        "results-data/bundles/sf1.override.json",
        ".github/workflows/validate-submission.yml",
        "_project/scripts/soundness_paths.py",
        ".github/workflows/pr.yml",
        ".github/workflows/release-canary.yml",
        ".github/workflows/trunk.yml",
        ".github/workflows/nightly-v2.yml",
        ".github/workflows/new-example.yml",
        "scripts/pr_arm.py",
        "scripts/pr_landing.py",
        "scripts/pr_stale_base.py",
        "_project/scripts/batch_scope_paths.py",
        "_project/scripts/pyproject.toml",
        "_project/scripts/uv.lock",
        "_project/scripts/vendor/tractable-2.0.0-py3-none-any.whl",
        "scripts/remote_closeout.py",
        "benchbox/platforms/spark.py",
        "benchbox/platforms/_spark_helpers.py",
        "tests/integration/platforms/test_spark_rerun_processes_live.py",
    ],
)
def test_soundness_predicate_matches_review_required_paths(path: str) -> None:
    assert MATCHER.is_soundness_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "benchbox/core/tpchavoc/benchmark.py",
        "benchbox/core/query_plans/comparison.py",
        "_project/decisions/independent-publication-a0-freeze-2026-08-31.md",
        "docs/internal/adr/adr-independent-publication-authorities.md",
        "docs/internal/adr/adr-duckdb-datasketches-vendoring.md",
        "docs/internal/adr/adr-published-results-slim-corpus-branch.md",
        "docs/internal/independent-publication-threat-model.md",
        "docs/internal/independent-publication-contract.md",
        "docs/internal/results-phase-2-runbook.md",
        "docs/internal/results-phase-3-runbook.md",
        "docs/internal/site-deploy.md",
        "docs/reference/threat-model.md",
        "tests/unit/scripts/test_soundness_paths.py",
        "AGENTS.md",
        ".github/workflowsx/new-example.yml",
        "scripts/pr_arm.py.bak",
        "_project/scripts/vendor/unrelated-2.0.0-py3-none-any.whl",
        "_sources/tpc-h/dbgen/answersx/q1.out",
        "_sources/tpc-ds/answer_sets_backup/1.ans",
        "",
        "benchbox/sql_compat/rules/clickhouse_rewrites.py",
        "benchbox/sql_compat/registry.py",
        "benchbox/sql_compat/actions.py",
        "benchbox/platforms/base/result_capture_helpers.py",
        "benchbox/platforms/base/adapter.py",
        "benchbox/platforms/duckdb.py",
        "benchbox/platforms/base/tuning_trust_helpers.py",
        "benchbox/core/tuning/coverage.py",
        "benchbox/core/tuning/modes.py",
        "benchbox/core/tuning/introspection.py.bak",
        "benchbox/core/tuning/metadata_helpers.py",
        "benchbox/platforms/duckdb_introspection_notes.md",
        "benchbox/platforms/clickhouse/adapter.py",
        "benchbox/core/results/exporter.py",
        "benchbox/core/results/anonymization.py.bak",
        "benchbox/core/results/anonymization_specs.yaml.example",
        "results-data/bundles/tpch/duckdb/sf1.json",
        "results-data/bundles/tpch/duckdb/sf1.plans.json",
        "results-data/corpus-inventory.json",
        "publicationx",
        "publicationx/notes.md",
        "scripts/publicationx/check.py",
        "benchbox/core/equivalencex",
        "benchbox/core/equivalencex/helpers.py",
        "benchbox/core/query_plans/parsersx/spark.py",
        "benchbox/core/expected_resultsx/loader.py",
    ],
)
def test_soundness_predicate_ignores_fast_default_paths(path: str) -> None:
    assert MATCHER.is_soundness_path(path) is False


def test_soundness_prefixes_are_directory_prefixes() -> None:
    assert all(rule.pattern.endswith("/") for rule in MATCHER.rules if rule.kind == "prefix")


def test_soundness_files_glob_duality_stays_pinned() -> None:
    assert soundness.Rule("glob", "results-data/bundles/**/*.override.json") in MATCHER.rules
    assert MATCHER.is_soundness_path("results-data/bundles/tpch/duckdb/sf1.override.json") is True
    assert MATCHER.is_soundness_path("results-data/bundles/x.override.json.bak") is False


TUNING_TRUST_FILES = (
    "benchbox/platforms/base/tuning_trust.py",
    "benchbox/core/tuning/introspection.py",
    "benchbox/core/tuning/applied_ledger.py",
    "benchbox/core/tuning/capability_registry.py",
    "benchbox/core/tuning/metadata.py",
    "benchbox/core/tuning/reconciliation.py",
    "benchbox/platforms/clickhouse/introspection.py",
    "benchbox/platforms/dataframe/tuning_trust.py",
)
TUNING_TRUST_GLOB = "benchbox/platforms/*_introspection.py"


def test_tuning_trust_paths_are_pinned_in_manifest() -> None:
    manifest = MANIFEST_PATH.read_text(encoding="utf-8").splitlines()
    for path in TUNING_TRUST_FILES:
        assert f"file\t{path}" in manifest
        assert (ROOT / path).is_file(), f"{path} no longer exists; update the soundness manifest"
        assert MATCHER.is_soundness_path(path) is True
    assert f"glob\t{TUNING_TRUST_GLOB}" in manifest
    candidates = sorted((ROOT / "benchbox" / "platforms").rglob("*.py"))
    introspection_modules = [
        module for module in candidates if fnmatch.fnmatchcase(module.relative_to(ROOT).as_posix(), TUNING_TRUST_GLOB)
    ]
    assert introspection_modules, "the platform introspection glob matches no module"
    for module in introspection_modules:
        assert MATCHER.is_soundness_path(module.relative_to(ROOT).as_posix()) is True


def test_tuning_trust_glob_covers_nested_introspection_modules() -> None:
    nested = "benchbox/platforms/clickhouse/custom_introspection.py"
    assert fnmatch.fnmatchcase(nested, TUNING_TRUST_GLOB) is True
    assert MATCHER.is_soundness_path(nested) is True
    top_level = {path.name for path in (ROOT / "benchbox" / "platforms").glob("*_introspection.py")}
    assert "custom_introspection.py" not in top_level


def test_any_soundness_path_recognises_tuning_trust_paths() -> None:
    assert MATCHER.any_soundness_path(["docs/internal/nightly-t3.md", *TUNING_TRUST_FILES[:1]]) is True
    assert MATCHER.any_soundness_path(["benchbox/platforms/duckdb_introspection.py"]) is True
    assert MATCHER.any_soundness_path(["benchbox/platforms/base/adapter.py", "benchbox/platforms/duckdb.py"]) is False


SELECTION_LOGIC_FILES = (
    "scripts/coverage_test_selection.py",
    "scripts/coverage_map.ini",
    "_project/scripts/preflight_targets.py",
    "scripts/heavy_tier_needed.py",
    ".github/path-filters.yml",
    "scripts/path_filter_decision.py",
    "scripts/ci_units.py",
    ".github/ci-units.yml",
)


def test_selection_logic_paths_are_pinned_in_manifest() -> None:
    manifest = MANIFEST_PATH.read_text(encoding="utf-8").splitlines()
    for path in SELECTION_LOGIC_FILES:
        assert f"file\t{path}" in manifest
        assert (ROOT / path).is_file(), f"{path} no longer exists; update the soundness manifest"
        assert MATCHER.is_soundness_path(path) is True


TRANSLATION_FILES = (
    "benchbox/utils/dialect_utils.py",
    "scripts/sqlglot_runtime_baseline.json",
    "scripts/sync_sqlglot_runtime.py",
    "scripts/check_sqlglot_repro_retirement.py",
    "Makefile",
    "tests/unit/scripts/test_sql_execution_gate.py",
    "tests/unit/scripts/test_sync_sqlglot_runtime.py",
    "tests/unit/scripts/test_check_sqlglot_repro_retirement.py",
    "tests/unit/utils/test_dialect_utils.py",
    "tests/unit/utils/test_apply_rewrite.py",
    "tests/unit/utils/test_apply_rewrite_engines.py",
    "tests/unit/utils/test_translate_ddl.py",
)
TRANSLATION_PREFIXES = (
    "benchbox/_vendor/",
    "make/",
    "scripts/sql_execution_gate/",
    "tests/unit/sql_compat/",
)
TRANSLATION_DATA_FILES = (
    "scripts/sql_execution_gate/expected_differences.json",
    "tests/unit/sql_compat/golden_corpus/recorded/area_ddl.json",
    "tests/unit/sql_compat/golden_corpus/frozen/area_ddl.json",
    "tests/unit/sql_compat/test_fork_golden_corpus.py",
    "tests/unit/sql_compat/test_wrapper_matches_fork.py",
    "tests/unit/sql_compat/test_vendored_sqlglot_bypass.py",
    "tests/unit/sql_compat/test_translate_sql_delegation.py",
    "tests/unit/sql_compat/test_datafusion_fork_rewrites_reference.py",
    "benchbox/_vendor/sqlglot.json",
)


def test_translation_paths_are_pinned_in_manifest() -> None:
    manifest = MANIFEST_PATH.read_text(encoding="utf-8").splitlines()
    for path in TRANSLATION_FILES:
        assert f"file\t{path}" in manifest
        assert (ROOT / path).is_file(), f"{path} no longer exists; update the soundness manifest"
        assert MATCHER.is_soundness_path(path) is True
    for prefix in TRANSLATION_PREFIXES:
        assert f"prefix\t{prefix}" in manifest
        assert (ROOT / prefix).is_dir(), f"{prefix} no longer exists; update the soundness manifest"
    for path in TRANSLATION_DATA_FILES:
        assert (ROOT / path).is_file(), f"{path} no longer exists; update the soundness manifest"
        assert MATCHER.is_soundness_path(path) is True


def test_translation_prefixes_cover_every_file_beneath_them() -> None:
    covered: list[str] = []
    for prefix in TRANSLATION_PREFIXES:
        covered += [
            path.relative_to(ROOT).as_posix()
            for path in sorted((ROOT / prefix).rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts
        ]
    assert any(path.endswith(".whl.zip") for path in covered), "no bundled runtime wheel archive"
    assert any(path.startswith("scripts/sql_execution_gate/") and path.endswith("gate.py") for path in covered)
    assert any("golden_corpus/area_" in path and path.endswith(".py") for path in covered)
    assert any("/recorded/" in path for path in covered)
    assert any("/frozen/" in path for path in covered)
    for path in covered:
        assert MATCHER.is_soundness_path(path) is True, path


@pytest.mark.parametrize(
    "path",
    [
        "benchbox/_vendorx/sqlglot.json",
        "benchbox/utils/dialect_utils.py.bak",
        "benchbox/utils/dialect_helpers.py",
        "scripts/sqlglot_runtime_baseline.json.bak",
        "scripts/sql_execution_gatex/gate.py",
        "scripts/sync_sqlglot_runtime.py.bak",
        "tests/unit/sql_compatx/golden_corpus/area_ddl.py",
        "tests/unit/sql_compat.py",
    ],
)
def test_translation_paths_do_not_overmatch_neighbours(path: str) -> None:
    assert MATCHER.is_soundness_path(path) is False
