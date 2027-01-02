<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# CI Checkout Depth and History Requirements

This document records the checkout depth baseline, classification of checkouts across
all GitHub Actions workflows, the catalog of history-dependent tests, and the rationale
for retaining full history on specific jobs.

## 1. Baseline Checkout Durations

Measured from recent GitHub Actions runs on `ubuntu-latest` with `actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09`
and `fetch-depth: 0`:

| Job | Workflow | Baseline Checkout Duration |
|---|---|---|
| `medium-collect` | `ci.yml` | 20 s |
| `medium-test (shard 1)` | `ci.yml` | 24 s |
| `test (ubuntu-latest, 3.14)` | `ci.yml` | 24 s |
| `correctness-gate (a)` | `ci.yml` | 23 s |
| `correctness-gate (b)` | `ci.yml` | 26 s |
| `ci-paths` | `ci.yml` | 24 s |
| `lint` | `ci.yml` | 24 s |

Jobs with `fetch-depth: 0` download the full commit history, all branches, and all tags,
averaging 20–26 seconds of runner time per job before dependency caching or compilation begins.
The repository has grown since: in run 52644085180 (30 December 2026) the same checkouts took
48–70 s, against 7 s at depth 1.

### Full history without old file contents

In `ci.yml`, `ci-paths`, `content-guard`, `code-lint`, `code-test`, `medium-collect` and `results-data` use
`fetch-depth: 0` with `filter: blob:none`. They get every commit and tree, so merge bases,
ancestry checks and name-only diffs work as before, but Git downloads the contents of an old file only when a
command reads it. Do not use the filter where a job reads many old files one at a time: each read is a
separate download. `short-checks` and `medium-test` keep the full download because `test_ledger_seed.py` does that.

## 2. Checkout Classification

Checkouts are classified into four classes based on their actual git requirements:

- **Tree-only (T):** Needs only the checked-out commit tree (`HEAD`). `git show HEAD:...`,
  `git ls-files`, `git check-attr`, and compilation require no commit history. Safe for `fetch-depth: 1`.
- **Exact-object / Ref (X):** Needs specific commits, trees, or objects from another ref
  (e.g. comparing against the `develop` tip or reading an exact recorded SHA from a fixture).
  Safe with a shallow checkout plus a targeted `git fetch --depth=1 origin <ref>`.
- **Ancestry / Range (A):** Uses `git merge-base`, `git rev-list`, `git log A..B`, `A...B` three-dot diffs,
  or `git merge-base --is-ancestor`. Must retain sufficient commit ancestry or full depth.
- **Tag / Release (G):** Uses `git tag --list`, `git describe`, or annotated tag inspection.
  Must retain tags and tag ancestry.

### Classification Table

| Workflow | Job | Class | Current Depth | Target Depth | Rationale |
|---|---|---|---|---|---|
| `trunk.yml` | `required-local-cases` | T | 0 | 1 | Runs make target with no git commands beyond `git rev-parse HEAD`. |
| `trunk.yml` | `tpcds-parity-draws` | T | 0 | 1 | Parity report generation uses no git history. |
| `trunk.yml` | `correctness-gate` | T | 0 | 1 | Make-driven correctness tests require only HEAD tree. |
| `ci.yml` | `correctness-gate` | T | 0 | 1 | Same as trunk correctness-gate. |
| `comment-policy-nightly.yml` | `scan` | T | 0 | 1 | Runs `scripts/run_comment_policy.py --full` which compares HEAD against HEAD. |
| `nightly-v2.yml` | `drift` | T | 0 | 1 | Scans the develop checkout; no extra fetch. |
| `ci.yml` | `code-test` | T (blocked) | 0 | 1 (after test fix) | Fast tier; the corpus bijection tests that need the recorded commit are now medium tier, so a shallow checkout needs a fresh audit of the remaining fast tests. |
| `trunk.yml` | `fast` | T (blocked) | 0 | 1 (after test fix) | Fast tier; same dependency as code-test. |
| `ci.yml` | `medium-collect` | T (blocked) | 0 | 1 (after test fix) | Pytest collection; `test_ledger_seed` no longer fetches at import time, so a shallow checkout needs a fresh audit of the remaining collection-time git use. |
| `trunk.yml` | `medium-collect` | T (blocked) | 0 | 1 (after test fix) | Same as ci.yml medium-collect. |
| `trunk-coverage.yml` | `medium-collect` | T (blocked) | 0 | 1 (after test fix) | Same as ci.yml medium-collect. |
| `ci.yml` | `medium-test` | A+X (blocked) | 0 | 1 (after test fix) | 4 shards; blocked by 3 tests needing history or base ref. |
| `trunk.yml` | `medium-test` | A+X (blocked) | 0 | 1 (after test fix) | Same as ci.yml medium-test. |
| `trunk-coverage.yml` | `medium-test` | A+X (blocked) | 0 | 1 (after test fix) | Same as ci.yml medium-test. |

### Exemptions: Jobs Retaining Full History (`fetch-depth: 0`)

The following jobs **must not** use shallow checkouts because their core function requires git ancestry:

- **`ci.yml` `ci-paths`:** Uses three-dot diffs (`$EVENT_BASE_SHA...HEAD`), `git merge-base --is-ancestor`,
  `path_filter_decision.py`, and `coverage_test_selection.py` ancestry traversals to route PR tests.
- **`ci.yml` `short-checks`:** Its comment-policy step runs `scripts/run_comment_policy.py`, which derives the
  ownership base via `git merge-base` with the base branch and verifies ancestry against bootstrap commits. The
  spellcheck, results-data and docs checks in the same job need only the tree and share that checkout.
- **`trunk.yml` `comment-policy-scan`:** Pinned by `test_trunk_workflow.py:158` to assert full checkout depth.
- **`trunk-coverage.yml` `coverage-map-staleness`:** Runs `coverage_map_staleness.py` which executes
  `git rev-list --count map..base` to count commits behind develop.
- **`trunk-coverage.yml` `medium-coverage-map`:** `fetch-map` verifies `--is-ancestor` against develop.
- **`soundness-merge-digest.yml`:** Walks `git log --first-parent since..ref` to build the soundness digest.
- **`site-inputs.yml`:** Checks `git merge-base --is-ancestor` between the parent core commit and current head.
- **`validate-submission.yml`:** Runs three-dot diff `git diff BASE...MERGE`.
- **`release-v2.yml` `admit`:** Inspects annotated tags (`git cat-file -t TAG`), checks `--is-ancestor`
  against develop, and verifies tag signatures.
- **`release-v2.yml` `uat-reuse`:** Verifies that the candidate RC tag commit is an ancestor of the release commit.

## 3. History-Dependent Tests Catalog

Audit of the test suite identified three test modules with hidden git history dependencies:

1. **`tests/unit/test_canary_impact_live.py:30-37`**
   - **Behavior:** Executes `git diff --name-only <sha>^ <sha>` for four historical commit SHAs
     (`68fb5a071`, `5e9284a2c`, `ed3e39a9c`, `2384c3ee7`).
   - **Failure in shallow clone:** Hard failure (`CalledProcessError`) because historical parent commits are not present.
   - **Remediation:** Provide frozen changed-file fixtures for the test cases so real git history is not queried.

2. **`tests/uat/test_no_cli_surface_drift.py:348-360`**
   - **Behavior:** Resolves `origin/develop` and calls `git merge-base origin/develop HEAD` on the working repository.
   - **Failure in shallow clone:** On a PR branch checked out at depth 1, `origin/develop` is absent so the test skips silently;
     if fetched at depth 1, `git merge-base` finds no common ancestor and fails.
   - **Remediation:** Accept `BENCHBOX_BASE_REF` or skip explicitly with a documented reason when running in a shallow environment without base ancestry.

3. **`tests/unit/scripts/publication/test_ledger_seed.py`**
   - **Behavior:** At module import time, runs `git cat-file -e` on `RECORDED_SOURCE` (from `publication/ledger-seed.json`)
     and fetches nothing. The seed records a `develop` commit that is an ancestor of the checkout, so a full-history
     checkout always has it; in a shallow checkout the recorded-source tests skip, and the guard test fails unless
     `BENCHBOX_ALLOW_MISSING_DEVELOP_HISTORY=1`. The module is medium tier, which runs only in full-history jobs.

4. **`tests/unit/scripts/publication/test_check_corpus_bijection.py`**
   - **Behavior:** Fast tier; needs only the checked-out tree. The two bijection tests that read `RECORDED_SOURCE`
     with `git ls-tree` and `git show` live in the medium-tier `test_ledger_seed.py` under its `skip_no_ref` guard,
     so shallow fast-tier jobs such as the nightly Windows run never collect them.
