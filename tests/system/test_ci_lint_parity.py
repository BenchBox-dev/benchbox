from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

import scripts.check_make_targets as make_targets
from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = pytest.mark.medium

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PR_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PUBLICATION_DOCS_WORKFLOW = None
MAKEFILE = REPO_ROOT / "Makefile"
LINT_JOB_ID = "code-lint"

GUARD_ID_PREFIX = "guard-"
AGGREGATOR_STEP_NAME = "lint-guard-summary"

SETUP_STEP_NAMES = {"Install dependencies"}

EXCLUDED_STEPS: dict[str, str] = {
    "Check QuestDB table ownership and compare TPC-H money with DuckDB": (
        "The hosted job provides a disposable pinned QuestDB service for live ownership and decimal checks."
    ),
    "Run promoted regression reproducers": (
        "Promoted slow and medium regression reproducers; they are intentionally CI-gated, run here so they stay "
        "off the unit-test job's critical path, and are not silently represented by the fast local lane."
    ),
    "Warn about docs contract changes against the PR base": (
        "Warn-only comparison against the pull request base commit, which only exists in the PR checkout; it always "
        "exits 0 and `make docs-contract-diff BASE_REF=<sha>` runs it locally."
    ),
}

MERGE_GATE_WORKFLOWS = {
    "ci.yml": PR_WORKFLOW,
}
MERGE_GATE_SETUP_NAMES = {
    "Install Python dependencies",
    "Checkout code",
    "Checkout repository",
    "Install dependencies",
    "Install focused test dependencies",
    "Create virtual environment",
    "Fetch base branch",
    "Recreate path lists",
}
MERGE_GATE_NON_GUARD_JOBS = {
    "certification-identity",
    "ci-required-result",
    "core",
    "explorer",
    "results-data",
    "docs",
    "tooling",
}
MERGE_GATE_GUARD_TOKENS = (
    "guard",
    "check",
    "verify",
    "validate",
    "drift",
    "parity",
    "hygiene",
    "isolation",
    "audit",
    "test",
    "lint",
)

MERGE_GATE_LOCAL_EQUIVALENTS: dict[tuple[str, str, str], str] = {
    ("ci.yml", "code-test", "Run local slow tests in changed files"): "test-changed-slow",
    ("ci.yml", "tuning-liveness", "Run real-CLI tuning liveness matrix"): "tuning-liveness-gate",
    ("ci.yml", "sql-execution-evidence", "Run the executed SQL comparison gate"): "sql-execution-gate",
    ("ci.yml", "pr-uat-slice", "Run stage 1 of the release gate for seven local engines at scale 0.01"): "uat-sweep",
    ("ci.yml", "package-smoke", "Build package"): "test-package",
    ("ci.yml", "package-smoke", "Run the README first command from the built wheel"): "test-package",
    ("ci.yml", "ci-paths", "Check paths linked from the published site documentation"): "site-linked-paths-check",
    ("ci.yml", "ci-paths", "Check release content"): "release-check",
    ("ci.yml", "ci-paths", "Check changelog fragments"): "changelog-check",
    ("pr-hold.yml", "hold", "Require a changelog entry for the current title"): "changelog-check",
    ("ci.yml", "short-checks", "Enforce comment and docstring policy"): "comment-policy-check",
    ("ci.yml", "short-checks", "Enforce pinned notice drift"): "comment-policy-check",
    ("ci.yml", "api-contract-check", "Verify public API symbols against the released wheel"): "api-contract-check",
    ("ci.yml", "content-guard", "Validate YAML hygiene"): "pr-content-guard",
    ("ci.yml", "content-guard", "Validate artifact hygiene"): "pr-content-guard",
    ("ci.yml", "content-guard", "Validate markdown hygiene"): "pr-content-guard",
    ("ci.yml", "skill-integrity", "Validate skill config, receipt, and tool pin"): "skill-integrity-check",
    ("ci.yml", "skill-integrity", "Validate tracked artifact hygiene"): "skill-integrity-check",
    ("ci.yml", "skill-integrity", "Enforce untracked mirror boundary"): "ci-lint",
    ("ci.yml", "ci-paths", "Enforce untracked handoff boundary"): "ci-lint",
    ("ci.yml", "code-lint", "Lint and format check with ruff"): "ci-lint",
    ("ci.yml", "code-lint", "Type check with ty"): "ci-lint",
    ("ci.yml", "code-lint", "Validate test marker annotations"): "ci-lint",
    ("ci.yml", "code-lint", "Validate import layering"): "ci-lint",
    ("ci.yml", "code-lint", "Validate Windows antipatterns"): "ci-lint",
    ("ci.yml", "code-lint", "Validate artifact hygiene"): "ci-lint",
    ("ci.yml", "code-lint", "Validate agent instruction authority and efficiency"): "ci-lint",
    ("ci.yml", "code-lint", "Validate no agent authorship or attribution in PR commits"): "ci-lint",
    ("ci.yml", "code-lint", "UAT spec LOC table drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Compatibility governance drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Corpus rule reader guard"): "ci-lint",
    ("ci.yml", "code-lint", "Platform manifest drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Oracle coverage map drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Public contract drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Documentation contracts drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Dependency inventory drift check"): "ci-lint",
    ("ci.yml", "code-lint", "Untracked skill-mirror drift guard (cloud parity)"): "ci-lint",
    ("ci.yml", "code-lint", "Check for unsafe patch() string paths in tests"): "ci-lint",
    ("ci.yml", "code-lint", "Check added or modified tests for assertion-free and tautological bodies"): "ci-lint",
    ("ci.yml", "code-lint", "Report pytest skip sites added against the PR base"): "ci-lint",
    ("ci.yml", "correctness-gate", "Run the required local-engine cases"): "test-required-local-cases",
    ("ci.yml", "correctness-gate", "Run the polars-df smoke and cross-surface gates on Polars 2.0.0"): (
        "polars-df-compat-check"
    ),
    ("ci.yml", "parity-check", "Verify parity fixtures match Python source"): "parity-check",
    ("ci.yml", "short-checks", "Validate examples and docs references"): "docs-validate",
    ("ci.yml", "short-checks", "Generate documentation inputs"): "docs-generate",
}

MERGE_GATE_EXEMPTIONS: dict[tuple[str, str, str], str] = {
    ("ci.yml", "ci-paths", "Check the default read model against the site deploy source"): (
        "Compares the default with the pull request's tested base commit and reads benchbox-site main only when it "
        "changed; run it locally with "
        "uv run -- python scripts/check_read_model_default.py --base-ref origin/develop."
    ),
    ("ci.yml", "snowflake-connector5", "Run Snowflake unit tests on snowflake-connector-python 5.x"): (
        "The Snowflake unit tests that make test-fast and pr-preflight already run, repeated against "
        "snowflake-connector-python 5.x while the lock stays on 4.x; run the step's command locally to reproduce."
    ),
    ("ci.yml", "generator-volume", "Run the generator volume gate"): (
        "A heavy SF 1 DuckDB run, so it has no Make target (the target count is capped); run it locally with "
        "make heavy-run CMD='uv run -- python -m scripts.generator_volume_gate --base-ref origin/develop'."
    ),
    (
        "ci.yml",
        "tpcdi-proof",
        "Run TPC-DI at scale 0.01 on every admitted engine from the built wheel, prove "
        "Java is never invoked and compare the warehouses",
    ): (
        "Builds the wheel, installs it with each admitted engine at its qualified version in a clean environment and "
        "runs the public scale 0.01 command on each engine listed by scripts/tpcdi/compare_cross_engine.py --cells "
        "(container engines on their compose stack) with a failing java shim first on PATH, so it has no Make "
        "target (the "
        "target count is capped); run it locally with make heavy-run CMD='sh <script that puts "
        "scripts/tpcdi/no_java_shim first on PATH, unsets JAVA_HOME and BENCHBOX_JAVA_HOME, and for each engine in "
        "uv run -- python scripts/tpcdi/compare_cross_engine.py --cells runs benchbox run --platform <engine> "
        "--benchmark tpcdi "
        "--scale 0.01 "
        "--phases generate,load,power with "
        "BENCHBOX_TPCDI_WAREHOUSE_EXPORT set, then "
        "uv run -- python scripts/tpcdi/check_subscale_result.py <output dir> and "
        "uv run -- python scripts/tpcdi/compare_cross_engine.py on the exports>'."
    ),
    ("ci.yml", "native-datagen-parity", "Run the derived TPC consumer smoke suites on the shipped default"): (
        "Runs the derived TPC consumers' smoke suites on the shipped default backend against the pinned "
        "benchbox-datagen wheel, so it has no Make target (the target count is capped); run it "
        "locally with make heavy-run CMD='BENCHBOX_REQUIRE_NATIVE_DATAGEN=1 uv run -- python "
        "-m pytest -n 0 tests/integration/test_native_derived_consumers.py "
        "tests/integration/test_tpchavoc_duckdb.py tests/integration/test_read_primitives_integration.py "
        "tests/integration/test_write_primitives_duckdb.py tests/integration/test_transaction_primitives_duckdb.py "
        "tests/integration/test_datavault_duckdb.py tests/integration/test_tpcds_obt_etl.py'."
    ),
    ("ci.yml", "native-datagen-parity", "Generate and dry-run ai_primitives without a query generator"): (
        "Runs benchbox datagen and benchbox run --dry-run for ai_primitives, so it has no Make target (the target "
        "count is capped); run the two commands in the step locally."
    ),
    (
        "ci.yml",
        "native-datagen-parity",
        "Verify native datagen parity, SSB, TPC-H Skew and synthetic benchmark golden hashes and the query corpus replay",
    ): (
        "Compares the pinned benchbox-datagen wheel's TPC-H and TPC-DS output with the bundled dbgen and dsdgen at "
        "every verified scale up to SF 1 (the step sets BENCHBOX_NATIVE_PARITY_SCALES; the pin-change job adds SF 10), "
        "checks SSB, TPC-H Skew, H2ODB, Vector Search, CoffeeShop, ClickBench, JoinOrder, AMPLab and TSBS per-table hashes and row counts, and replays the frozen query corpus and the "
        "published bundles' recorded parameters, so it has no Make target (the target count is capped); run it "
        "locally with make heavy-run CMD='BENCHBOX_REQUIRE_NATIVE_DATAGEN=1 uv run -- python -m pytest -m slow -n 0 "
        "tests/integration/test_native_datagen_backend.py tests/integration/test_native_ssb_backend.py "
        "tests/integration/test_native_tpch_skew_backend.py tests/integration/test_tpch_skew_duckdb.py "
        "tests/integration/test_native_h2odb_vector_search_backend.py "
        "tests/integration/test_native_synthetic_backend.py "
        "tests/integration/test_native_query_generation.py'."
    ),
    (
        "ci.yml",
        "native-datagen-parity",
        "Compare released native TPC-DI files against pinned DIGen hashes without Java",
    ): (
        "Generates TPC-DI staging at SF 3 and 5 and checks source counts, the report, and pinned DIGen file hashes. "
        "Run locally with make heavy-run CMD='uv run -- python -m pytest -m resource_heavy -n 0 "
        "tests/integration/core/test_tpcdi_native_staging_parity.py -k released_native_staging'."
    ),
    (
        "ci.yml",
        "tpcdi-proof",
        "Prove a TPC-DI reader sees each step only before or after it during an incremental update",
    ): (
        "Reads the warehouse during a real SF 0.01 incremental update on DuckDB, DataFusion, ClickHouse Local and "
        "Polars Delta, and after a mid-batch failure on each. Run locally with make heavy-run CMD='uv run -- "
        "python -m pytest "
        "-m resource_heavy -n 0 tests/integration/core/test_tpcdi_concurrent_reader_visibility.py'."
    ),
    ("ci.yml", "tpcdi-engine", "Prove a TPC-DI reader sees each step only before or after it on this engine"): (
        "Needs the engine's server from docker/<engine>/docker-compose.yml. With it running, run locally with "
        "make heavy-run CMD='uv run -- python -m pytest -m resource_heavy -n 0 "
        "tests/integration/core/test_tpcdi_concurrent_reader_visibility.py -k <engine>'."
    ),
    (
        "ci.yml",
        "tpcdi-pyspark-readers",
        "Prove PySpark SQL keeps readers, failed publications and wall-clock times right",
    ): (
        "Needs Java 17 or 21 and the Delta Lake jar in PYSPARK_SUBMIT_ARGS. Run locally with "
        "make heavy-run CMD='uv run -- python -m pytest -m resource_heavy -n 0 "
        "tests/integration/core/test_tpcdi_concurrent_reader_visibility.py -k pyspark_sql' "
        "with BENCHBOX_REQUIRE_PYSPARK=1."
    ),
    ("ci.yml", "tpcdi-engine", "Check that values that cannot be converted fail the Stream Load"): (
        "Needs the engine's server from docker/<engine>/docker-compose.yml. With it running, run locally with "
        'make heavy-run CMD=\'uv run -- python -m pytest -m "" -n 0 '
        "tests/integration/platforms/test_tpcdi_stream_load_values_live.py -k <engine>'."
    ),
    ("ci.yml", "tpcdi-engine", "Run the TPC-DI DataFrame family on LakeSail with every SQL entry point refused"): (
        "Needs a Sail server on localhost:50051. With it running, run locally with make heavy-run "
        "CMD='uv run -- python -m pytest -m resource_heavy -n 0 "
        "tests/integration/core/test_tpcdi_dataframe_family_scale.py -k lakesail'."
    ),
    ("ci.yml", "tpcdi-engine", "Compare every TPC-DS DataFrame query on LakeSail with DuckDB"): (
        "Needs a Sail server on localhost:50051. With it running, run locally with make heavy-run "
        "CMD='uv run -- python -m pytest -m resource_heavy -n 0 "
        "tests/integration/platforms/test_lakesail_dataframe_queries.py'."
    ),
    ("ci.yml", "tpcdi-engine", "Compare DataFrame answers on text and native Parquet on LakeSail"): (
        "Needs a Sail server on localhost:50051. With it running, run locally with "
        "BENCHBOX_REQUIRE_LAKESAIL=1 uv run -- python -m pytest -n 0 "
        "tests/unit/platforms/test_native_parquet_default.py -k 'answers_match and lakesail'."
    ),
    ("ci.yml", "tpcdi-engine", "Check that a Stream Load with a lost answer loads its rows exactly once"): (
        "Needs the engine's server from docker/<engine>/docker-compose.yml. With it running, run locally with "
        'make heavy-run CMD=\'uv run -- python -m pytest -m "" -n 0 '
        "tests/integration/platforms/test_stream_load_exactly_once_live.py -k <engine>'."
    ),
    ("ci.yml", "tpcdi-engine", "Run TPC-DI at scale 0.01 on this engine and compare the warehouse with DuckDB"): (
        "Needs the engine's server from docker/<engine>/docker-compose.yml. With it running, run TPC-DI at scale "
        "0.01 and pass the export to scripts/tpcdi/compare_cross_engine.py."
    ),
    (
        "ci.yml",
        "tpcdi-proof",
        "Compare the TPC-DI DataFrame family on Polars, DataFusion, pandas, Dask and PySpark with the canonical SQL at scale 0.01",
    ): (
        "Generates TPC-DI staging at SF 0.01, runs the canonical SQL on DuckDB and compares the family-native "
        "transforms on Polars, DataFusion, pandas and Dask with it after each phase. Run locally with make heavy-run "
        "CMD='uv run -- python -m pytest -m resource_heavy -n 0 "
        "tests/integration/core/test_tpcdi_dataframe_family_scale.py'."
    ),
    (
        "ci.yml",
        "native-datagen-pin-parity",
        "Verify the new benchbox-datagen pin at SF 0.01, 0.1, 1 and 10 with result digests",
    ): (
        "Runs only when the benchbox-datagen pin changes: TPC-H and TPC-DS byte and Parquet parity plus TPC-H "
        "result digests at SF 0.01, 0.1, 1 and 10, where SF 10 needs a CI runner's disk, so it has no Make target "
        "(the target count is capped); run it locally up to SF 1 with make heavy-run "
        "CMD='BENCHBOX_REQUIRE_NATIVE_DATAGEN=1 BENCHBOX_NATIVE_PARITY_SCALES=0.01,0.1,1 uv run -- "
        "python -m pytest tests/integration/test_native_datagen_backend.py -m slow -n 0'."
    ),
    (
        "ci.yml",
        "datagen-combined-tree",
        "Run the reference, structural-bounds, stream-receipt and admission tests on the combined tree",
    ): (
        "Runs a fixed list of test files after the pull request's base branch is merged into its head in the CI "
        "checkout. It has no Make target (the target count is capped at 192); to reproduce, merge origin/develop "
        "into the branch and run uv run -- pytest on the step's file list. make test-fast does not cover it: it "
        "selects only fast-marked tests on the head alone, and the list includes a medium-marked file."
    ),
    ("ci.yml", "datagen-combined-tree", "Merge the latest base branch into the head"): (
        "Merges the pull request's base branch into its head inside the CI checkout and fails on a conflict; "
        "run git merge origin/develop in a scratch worktree to reproduce."
    ),
    ("ci.yml", "ci-paths", "Guard SQLGlot adoption on a maintenance line"): (
        "Hosted check on pull requests into a release/X.Y.x line; it reads the pull request base and body, "
        "which exist only on the hosted event, and its logic is pinned by "
        "tests/unit/scripts/test_check_line_sqlglot_adoption.py."
    ),
    ("ci.yml", "short-checks", "Check user-facing text for contributor references"): (
        "A fast unit test, tests/unit/cli/test_shipped_docs_urls.py, that make test-fast and "
        "pr-preflight already run; the hosted step exists only so Markdown-only changes run it."
    ),
    ("ci.yml", "short-checks", "Fail on copied project files and misplaced TPC-DI tool files"): (
        "A fast unit test, tests/unit/core/tpcdi/test_provenance_guard.py, that make test-fast and "
        "pr-preflight already run; the hosted step exists only so changes to paths that skip the unit tiers run it."
    ),
    ("ci.yml", "medium-test", "Verify the locked Theseus commit passed its required checks"): (
        "Hosted check; it queries the check runs of the locked Theseus commit through the Actions "
        "token, which has no local equivalent, and its logic is pinned by "
        "tests/unit/scripts/test_theseus_release_check.py."
    ),
    ("ci.yml", "ci-paths", "Validate TODO JSON/Git state contract"): (
        "Hosted classifier bootstrap; it runs before dependency installation and "
        "has no standalone Make target. The local preflight consumes the same "
        "classifier through pr-preflight."
    ),
    ("ci.yml", "ci-paths", "Flag changed paths read by later jobs"): (
        "Hosted job-output step; it turns the classifier's changed-path list into "
        "booleans so later jobs do not receive the full list, and has no local gate."
    ),
    ("ci.yml", "ci-paths", "Decide medium shards"): (
        "Hosted job-output step; it turns the heavy-tier decision and the coverage selection into the shard "
        "matrix for the medium-test job, and has no local gate."
    ),
    ("ci.yml", "ci-paths", "Fetch coverage test map"): (
        "Hosted artifact download; it fetches the coverage map through the Actions "
        "API with a GitHub token, which has no local equivalent."
    ),
    ("ci.yml", "ci-paths", "Select tests by coverage impact"): (
        "Hosted selection against the downloaded map for the PR base SHA; it needs "
        "the Actions artifact and the hosted path decision, so no Make target runs it."
    ),
    ("ci.yml", "ci-paths", "Select tests for the Windows leg"): (
        "Hosted reduction of the coverage selection to test files for the Windows runner; "
        "it reads the hosted selection artifact and path decision, so no Make target runs it."
    ),
    ("ci.yml", "windows-tests", "Run the selected and changed test files on Windows"): (
        "Windows-runner execution of the selected test files; the local macOS checkout has no Windows runner equivalent."
    ),
    ("ci.yml", "medium-collect", "Compile sources in parallel before collection"): (
        "Hosted parallel bytecode warm-up for the collection job; it asserts nothing and a local checkout keeps its own __pycache__."
    ),
    ("ci.yml", "medium-collect", "Collect the complete medium tier"): (
        "Hosted exact-SHA medium collection is consumed by both shards; local test-medium runs the same selector unsplit."
    ),
    ("ci.yml", "ci-paths", "Flag fast-baseline path changes"): (
        "Hosted path flag computed from the pull request merge ref before any repository script runs; it gates the "
        "baseline reproduction jobs, which have no local equivalent, and is pinned by "
        "tests/unit/workflows/test_ci_reproduce_fast_baseline.py."
    ),
    ("ci.yml", "collect-fast-tier-ids", "Collect the current fast tier"): (
        "Hosted collection whose ids are handed to the reproduce job as an artifact; reproducing a baseline needs "
        "the source-run artifacts through the hosted API, and local test-fast collects the same selector."
    ),
    ("ci.yml", "collect-fast-tier-base-ids", "Collect the base tree markers once in a clean worktree"): (
        "Hosted collection at the pull request's first parent in a clean worktree, handed to verify-fast-duration "
        "as an artifact before any pull-request code runs; the attribution logic is pinned by "
        "tests/unit/scripts/test_verify_fast_duration.py."
    ),
    ("ci.yml", "medium-test", "Partition the complete medium tier"): (
        "Hosted partitioning binds the shared collection artifact to this SHA; local test-medium runs the full set."
    ),
    ("ci.yml", "core", "Verify complete medium shard coverage"): (
        "Hosted evidence proves both medium shard assignments executed once; local test-medium runs the full set."
    ),
    ("ci.yml", "skill-integrity", "Clone skill sources to the configured checkout paths"): (
        "Hosted provenance step; it clones published skill sources into a fresh "
        "runner home, which a local checkout must not overwrite."
    ),
    ("ci.yml", "skill-integrity", "Preview, apply, verify, and re-check the skill mirrors"): (
        "Hosted source-materialization step; skill-integrity-check proves the "
        "local committed payload but does not clone remote source checkouts."
    ),
    ("ci.yml", "skill-integrity", "Audit instruction authority and PR commit identity"): (
        "The hosted command checks the immutable PR base range; ci-lint covers the "
        "current checkout and agent-commit-range-check covers local commits."
    ),
    ("ci.yml", "postgres-integration", "Wait for PostgreSQL service to be reachable"): (
        "Non-blocking service sample; the hosted container is deliberately not a "
        "local prerequisite for the required product lane."
    ),
    ("ci.yml", "postgres-integration", "Run PostgreSQL live integration tests"): (
        "Non-blocking live service sample; the hosted PostgreSQL container has no "
        "local equivalent in the required product lane."
    ),
    ("ci.yml", "publication-reconciliation", "Run publication plan reconciliation (live Git state)"): (
        "Hosted reconciliation reads the live tracker and publication refs; local "
        "preflight cannot safely substitute those mutable inputs."
    ),
    ("ci.yml", "audit-sha", "Validate changed audit develop SHA stamps"): (
        "Hosted audit lane compares the PR event base and merge-queue ancestry; "
        "those refs are not available as a stable local input."
    ),
    ("ci.yml", "ci-paths", "Check base branch"): (
        "Branch-identity guard with no local equivalent: the check reads the "
        "hosted PR base ref (`github.base_ref`), which has no meaning in a "
        "local checkout. The policy itself is pinned by "
        "tests/unit/workflows/test_stacked_pr_base_guard.py."
    ),
    ("ci.yml", "skill-integrity", "Run skill policy and instruction audit contracts"): (
        "The hosted contract bundle runs the complete policy/audit test set; the "
        "same tests run as part of the local full preflight rather than a separate "
        "lightweight Make target."
    ),
    ("ci.yml", "code-test", "Run fast tests"): "Covered by the local `test-fast` target.",
    ("ci.yml", "code-test", "Check fast-tier junit parses"): (
        "Non-blocking hosted parse of the fast-tier junit artifact; it cannot fail the job and has no local equivalent."
    ),
    ("ci.yml", "code-test", "Record fast-tier runner calibration"): (
        "Non-blocking hosted measurement of runner speed for the fast-tier junit artifact; it has no local equivalent."
    ),
    ("ci.yml", "medium-test", "Run medium tests for changed paths"): (
        "Runs the medium tests that `pr-preflight` maps from the changed paths; covered locally by `pr-preflight`."
    ),
    ("ci.yml", "code-test", "Pre-build the assertion-rewrite cache"): (
        "Cache warm-up for the fast lane; it asserts nothing and only shortens collection in the step after it."
    ),
    ("ci.yml", "medium-test", "Run medium speed tier"): "Covered by the local `test-medium` target.",
    ("ci.yml", "correctness-gate", "Load generated Delta and Iceberg tables on Spark 4.1"): (
        "Needs PySpark 4.1 over the locked version and Delta and Iceberg packages from Maven; run the file with "
        "`uv run --with 'pyspark==4.1.*'`."
    ),
    ("ci.yml", "correctness-gate", "Run bounded real-result correctness gate"): (
        "Covered by the local `test-correctness-gate` target."
    ),
    ("ci.yml", "postgres-integration", "Run TPC-Havoc PostgreSQL variant-equivalence sample"): (
        "Hosted PostgreSQL is an optional service sample; the local required lane "
        "does not start or substitute that service."
    ),
    (
        "ci.yml",
        "correctness-gate",
        "Run TPC-Havoc DataFusion variant-equivalence sample and .tbl load regression",
    ): ("Hosted integration sample with its own dependency/runtime; the local required lane does not substitute it."),
    ("ci.yml", "clickhouse-integration", "Run TPC-Havoc ClickHouse variant-equivalence sample"): (
        "Hosted ClickHouse is an optional service sample; the local required lane "
        "does not start or substitute that service."
    ),
    ("ci.yml", "package-smoke", "Test package installation"): "Covered by the local `test-package` target.",
    ("ci.yml", "dependency-audit", "Run security audit"): "Covered by the local `security-audit` target.",
    ("ci.yml", "audit-sha", "Fetch PR head for audit ancestry (merge queue only)"): (
        "Merge-queue-only ref preparation; those ephemeral refs do not exist in a stable local checkout."
    ),
    ("ci.yml", "ruleset-drift", "Compare live governance with the trusted runbook"): (
        "Hosted governance check reads the live ruleset via the API with a "
        "secret token; covered locally by tests/unit/test_ruleset_drift.py."
    ),
    ("ci.yml", "short-checks", "Corpus inventory is current"): (
        "Covered by the corpus inventory check inside the results-data unit; no separate local target."
    ),
    ("ci.yml", "short-checks", "Corpus validation"): (
        "Covered by results-data/validate_corpus.py run in the results-data unit; no separate local target."
    ),
    ("ci.yml", "short-checks", "Corpus path permits and deleted-bundle companions"): (
        "Runs scripts/validate_submission.py over the pull request's corpus diff, which has no stable local equivalent; "
        "the rules are covered by tests/unit/scripts/test_validate_submission.py."
    ),
    ("ci.yml", "short-checks", "Corpus, submission, and explorer-pipeline contract tests"): (
        "Covered by the local unit test lane running the same test files."
    ),
}


def _workflow_steps(path: Path) -> list[tuple[str, dict]]:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [
        (job_name, step)
        for job_name, job in workflow.get("jobs", {}).items()
        for step in job.get("steps", [])
        if isinstance(step, dict)
    ]


def _is_guard_shaped_step(job_name: str, step: dict) -> bool:
    name = str(step.get("name", ""))
    run = str(step.get("run", ""))
    if not run or name in MERGE_GATE_SETUP_NAMES or job_name in MERGE_GATE_NON_GUARD_JOBS:
        return False
    if name == AGGREGATOR_STEP_NAME:
        return False
    return job_name != LINT_JOB_ID and any(token in f"{name} {run}".lower() for token in MERGE_GATE_GUARD_TOKENS)


def _load_lint_job_steps() -> list[dict]:
    workflow = yaml.safe_load(PR_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"][LINT_JOB_ID]
    return job["steps"]


def _guard_commands() -> dict[str, list[str]]:
    commands: dict[str, list[str]] = {}
    for step in _load_lint_job_steps():
        name = step.get("name")
        run = step.get("run")
        if not name or not run:
            continue
        if name in SETUP_STEP_NAMES or name == AGGREGATOR_STEP_NAME:
            continue
        lines = [line.strip() for line in run.splitlines() if line.strip()]
        commands[name] = lines
    return commands


def _ci_lint_recipe_text() -> str:
    lines = make_targets.makefile_sources(REPO_ROOT).splitlines()
    start = None
    for i, line in enumerate(lines):
        if line == "ci-lint:":
            start = i + 1
            break
    assert start is not None, "Makefile has no top-level 'ci-lint:' target"

    recipe_lines = []
    for line in lines[start:]:
        if line.startswith("\t"):
            recipe_lines.append(line[1:])
        elif line.strip() == "":
            continue
        else:
            break
    return "\n".join(recipe_lines)


def _normalize_recipe_lines(recipe_text: str) -> list[str]:
    normalized = []
    for line in recipe_text.splitlines():
        stripped = line.strip()
        stripped = stripped.lstrip("@")
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            stripped = stripped[:-1].rstrip()
        if stripped.endswith(";"):
            stripped = stripped[:-1].rstrip()
        normalized.append(stripped)
    return normalized


def _command_satisfied(command: str, recipe_lines: list[str]) -> bool:
    make_target_match = re.match(r"^make\s+(\S+)$", command)
    if make_target_match:
        target = make_target_match.group(1)
        pattern = re.compile(rf"^(\$\(MAKE\)|make)\s+{re.escape(target)}$")
        return any(pattern.match(line) for line in recipe_lines)
    return command in recipe_lines


def test_lint_job_guards_run_in_ci_lint() -> None:
    guard_commands = _guard_commands()
    recipe_lines = _normalize_recipe_lines(_ci_lint_recipe_text())

    missing: list[str] = []
    for step_name, commands in guard_commands.items():
        if step_name in EXCLUDED_STEPS:
            continue
        for command in commands:
            if not _command_satisfied(command, recipe_lines):
                missing.append(f"{step_name!r}: {command!r}")

    assert not missing, (
        "ci.yml `lint` job guard(s) not mirrored in `make ci-lint` -- these "
        "will fire for the FIRST time in CI instead of locally. Add the "
        "command to the ci-lint recipe in the Makefile (or, if genuinely "
        "CI-only, add it to EXCLUDED_STEPS with a reason):\n  " + "\n  ".join(missing)
    )


def test_timing_policy_strict_command_is_mirrored_in_ci_lint() -> None:
    timing = next(step for step in _load_lint_job_steps() if step.get("id") == "guard-timing-policy")
    workflow_run = str(timing["run"])
    recipe_lines = _normalize_recipe_lines(_ci_lint_recipe_text())
    strict_command = "uv run -- python _project/scripts/timing_policy_check.py --strict"

    assert strict_command in recipe_lines
    assert strict_command in workflow_run


def test_fast_lane_guard_command_is_mirrored_in_ci_lint() -> None:
    guard = next(step for step in _load_lint_job_steps() if step.get("id") == "guard-fast-lane-markers")
    workflow_run = str(guard["run"])
    recipe_lines = _normalize_recipe_lines(_ci_lint_recipe_text())
    strict_command = "uv run -- python _project/scripts/fast_lane_ceiling_check.py --strict --manifest-from-env"

    assert strict_command in recipe_lines
    assert strict_command in workflow_run


def test_non_lint_merge_gate_guards_have_local_equivalent_or_documented_exemption() -> None:
    missing: list[str] = []
    for workflow_name, workflow_path in MERGE_GATE_WORKFLOWS.items():
        for job_name, step in _workflow_steps(workflow_path):
            if not _is_guard_shaped_step(job_name, step):
                continue
            key = (workflow_name, job_name, str(step.get("name", "")))
            if key in MERGE_GATE_LOCAL_EQUIVALENTS:
                continue
            if key in MERGE_GATE_EXEMPTIONS:
                continue
            missing.append(f"{workflow_name}:{job_name}:{key[2]}")

    assert not missing, (
        "merge-gate guard/check step(s) have neither a local equivalent nor a "
        "documented exemption; add one to MERGE_GATE_LOCAL_EQUIVALENTS or "
        f"MERGE_GATE_EXEMPTIONS: {missing}"
    )


def test_merge_gate_local_equivalents_and_exemptions_are_documented() -> None:
    makefile = "\n".join(
        path.read_text(encoding="utf-8") for path in [MAKEFILE, *sorted((REPO_ROOT / "make").glob("*.mk"))]
    )

    for key, target in MERGE_GATE_LOCAL_EQUIVALENTS.items():
        assert target in makefile, f"{key} local equivalent {target!r} is not discoverable in a Make target"

    assert all(reason.strip() for reason in MERGE_GATE_EXEMPTIONS.values())


@pytest.mark.parametrize("base_checker_present", [True, False], ids=["unsupported", "missing"])
def test_pinned_notice_gate_fails_closed_without_running_candidate_checker(
    tmp_path: Path, base_checker_present: bool
) -> None:
    step = next(
        step
        for job_name, step in _workflow_steps(PR_WORKFLOW)
        if job_name == "short-checks" and step.get("name") == "Enforce pinned notice drift"
    )

    def git(*args: str) -> str:
        result = subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True)
        return result.stdout.strip()

    git("init")
    git("config", "user.name", "Workflow smoke")
    git("config", "user.email", "workflow-smoke@example.invalid")
    (tmp_path / "LICENSE").write_text("pinned\n", encoding="utf-8")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    checker = scripts / "check_comment_cleanup_scope.py"
    if base_checker_present:
        checker.write_text("import argparse\nargparse.ArgumentParser().parse_args()\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")

    marker = tmp_path / "candidate-checker-executed"
    checker.write_text("from pathlib import Path\nPath('candidate-checker-executed').touch()\n", encoding="utf-8")
    (tmp_path / "LICENSE").write_text("changed\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "candidate")

    environment = os.environ.copy()
    environment.update({"BASE_REF": base, "RUNNER_TEMP": str(tmp_path)})
    script_path = tmp_path / "workflow-step.sh"
    script_path.write_text(step["run"], encoding="utf-8")
    result = subprocess.run(
        ["bash", "workflow-step.sh"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    if base_checker_present:
        assert "--check-drift" in result.stderr
    else:
        assert "Trusted pinned-notice checker is missing" in result.stderr
    assert not marker.exists()


def test_ci_lint_identity_check_is_gated_rather_than_fed_a_synthetic_identity() -> None:
    recipe = _ci_lint_recipe_text()
    assert "ci_lint_environment_gate.py agent-identity" in recipe, (
        "ci-lint no longer consults the environment gate before agent-identity-check"
    )
    assert "GIT_CONFIG_COUNT" not in recipe, (
        "the synthetic runner identity is back; the audit it fed is skipped on CI, so it feeds nothing"
    )
    assert "ci_lint_environment_gate.py agent-commit-range" not in recipe, (
        "agent-commit-range-check is gated; it is the merge-time authorship control and must always run"
    )
    assert "$(MAKE) agent-commit-range-check" in recipe


def test_excluded_steps_still_exist() -> None:
    current_step_names = {step.get("name") for step in _load_lint_job_steps()}
    stale = sorted(name for name in EXCLUDED_STEPS if name not in current_step_names)
    assert not stale, (
        "EXCLUDED_STEPS references ci.yml `lint`-job step name(s) that no "
        f"longer exist (renamed or removed) -- update the exclusion: {stale}"
    )


def test_guard_steps_follow_naming_convention() -> None:
    violations: list[str] = []
    for step in _load_lint_job_steps():
        name = step.get("name")
        step_id = step.get("id", "")
        has_run = "run" in step
        is_setup = name in SETUP_STEP_NAMES or "run" not in step
        is_aggregator = name == AGGREGATOR_STEP_NAME
        is_guard = has_run and not is_setup and not is_aggregator

        has_guard_id = step_id.startswith(GUARD_ID_PREFIX)
        has_continue_on_error = step.get("continue-on-error") is True

        if is_guard:
            if not has_guard_id:
                violations.append(f"{name!r}: guard step missing id prefix {GUARD_ID_PREFIX!r}")
            if not has_continue_on_error:
                violations.append(f"{name!r}: guard step missing `continue-on-error: true`")
        else:
            if has_guard_id:
                violations.append(f"{name!r}: non-guard step must not carry a {GUARD_ID_PREFIX!r} id")
            if has_continue_on_error:
                violations.append(f"{name!r}: non-guard step must not carry `continue-on-error: true`")

    assert not violations, (
        "code-lint step(s) violate the guard naming convention (id prefix "
        f"{GUARD_ID_PREFIX!r} + continue-on-error: true for guards, neither "
        "for setup/aggregator steps):\n  " + "\n  ".join(violations)
    )


@pytest.mark.parametrize("mismatch", ["pyspark", "scala", "delta-spark"])
def test_delta_cache_rejects_a_different_installed_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    helper = runpy.run_path(str(REPO_ROOT / ".github/actions/tpcdi-engine/delta_jars.py"))
    versions = dict(zip(("pyspark", "scala", "delta-spark"), helper["VERSIONS"], strict=True))
    versions[mismatch] = "0.0.0"
    for package in ("pyspark", "delta-spark"):
        info = tmp_path / f"{package.replace('-', '_')}-{versions[package]}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Name: {package}\nVersion: {versions[package]}\n", encoding="utf-8")
    jars = tmp_path / "pyspark" / "jars"
    jars.mkdir(parents=True)
    (jars / f"scala-library-{versions['scala']}.jar").touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(SystemExit, match="Expected Spark/Scala/Delta"):
        helper["cache_key"]()


@pytest.mark.parametrize("statuses", [(503, 200), (404,), (200,)], ids=["transient", "permanent", "corrupt"])
def test_delta_fetch_verifies_before_install_and_reuses_offline(
    tmp_path: Path, statuses: tuple[int, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    fetch = runpy.run_path(str(REPO_ROOT / ".github/actions/tpcdi-engine/delta_jars.py"))["verified_jar"]
    coordinate = "io.delta:delta-storage:4.5.0"
    payload = b"test jar"
    digest = hashlib.sha256(payload).hexdigest()
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(statuses[min(len(requests), len(statuses)) - 1])
            self.end_headers()
            self.wfile.write(b"corrupt" if statuses == (200,) else payload)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        repository = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            if len(statuses) == 1:
                with pytest.raises(SystemExit) as failure:
                    fetch(tmp_path, coordinate, digest, repository)
                assert coordinate in str(failure.value)
                assert repository in str(failure.value)
                assert not list(tmp_path.iterdir())
            else:
                jar = fetch(tmp_path, coordinate, digest, repository)
        finally:
            server.shutdown()
            thread.join()

    assert requests == ["/io/delta/delta-storage/4.5.0/delta-storage-4.5.0.jar"] * len(statuses)
    if len(statuses) > 1:
        assert fetch(tmp_path, coordinate, digest, repository).read_bytes() == payload
        jar.write_bytes(b"wrong cached version")
        with pytest.raises(SystemExit, match="SHA-256 mismatch"):
            fetch(tmp_path, coordinate, digest, repository)


def test_lint_guard_summary_step_exists() -> None:
    steps = _load_lint_job_steps()
    matches = [step for step in steps if step.get("name") == AGGREGATOR_STEP_NAME]
    assert matches, f"code-lint job has no {AGGREGATOR_STEP_NAME!r} step"
    assert len(matches) == 1, f"code-lint job has multiple {AGGREGATOR_STEP_NAME!r} steps"

    aggregator = matches[0]
    assert aggregator.get("id") == AGGREGATOR_STEP_NAME, (
        f"{AGGREGATOR_STEP_NAME!r} step must use a matching `id:` (found {aggregator.get('id')!r})"
    )
    assert aggregator.get("if") == "always()", (
        f"{AGGREGATOR_STEP_NAME!r} step must run with `if: always()` so it still reports after an earlier guard fails"
    )
    assert steps[-1] is aggregator, f"{AGGREGATOR_STEP_NAME!r} must be the last step in the code-lint job"


@pytest.mark.skipif(shutil.which("jq") is None, reason="the lint summary step uses jq")
@pytest.mark.parametrize("outcome", ["success", "skipped", "failure", "cancelled"])
def test_lint_guard_summary_accepts_only_success(tmp_path: Path, outcome: str) -> None:
    skip_without_posix_shell()
    aggregator = next(step for step in _load_lint_job_steps() if step.get("name") == AGGREGATOR_STEP_NAME)
    steps_context = {"guard-first": {"outcome": "success"}, "guard-second": {"outcome": outcome}}
    env = {
        **os.environ,
        "STEPS_CONTEXT": json.dumps(steps_context),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }

    result = run_posix_shell(aggregator["run"], cwd=tmp_path, env=env, capture_output=True, encoding="utf-8")

    assert result.returncode == (0 if outcome == "success" else 1), result.stdout + result.stderr
    assert (f"FAILED: guard-second ({outcome})" in result.stdout) is (outcome != "success")
