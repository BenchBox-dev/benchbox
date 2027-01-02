# Phase 2 Results Operations Runbook

Phase 2 is the PR-based community submission flow for the BenchBox public results
corpus. The product boundary and launch rationale live in
[`docs/internal/benchbox-results-platform-strategy.md`](benchbox-results-platform-strategy.md).
This runbook documents the current operating model only: contributor PRs target
`develop`, CI validates them, maintainers review them, and the
`BenchBox-dev/benchbox-site` deploy, fed by the core bundle, is the normal path that
rebuilds and deploys the static Explorer; no hosted API is involved.

`develop:results-data/` is the sole accepted corpus and the sole source of Explorer
result data ([ADR](adr/adr-develop-corpus-archive.md)). The `published-results` branch
is an inert archive ref: nothing writes to it, mirrors to it, or checks drift against it.

For independent publication, the contract is
[`independent-publication-contract.md`](independent-publication-contract.md).
Visibility, trust, withdrawal, and ranking eligibility are orthogonal presentation
fields owned with policy on `develop`; they do not create another corpus authority. A
merge to `develop` proves acceptance, not live deployment. Only an attested live
receipt proves publication.

## 1. Submission Lifecycle

### 1.1 Community submission (Phase 2)

1. Contributor runs `benchbox run ...` and `benchbox submit --output ./submission`.
2. Contributor copies the bundle files plus the generated `<result>.manifest.json` into `results-data/bundles/`.
3. Contributor regenerates `results-data/corpus-inventory.json`.
4. Contributor opens a PR against `develop`.
5. `Validate Submission` checks schema, hash integrity, timing sanity, and inventory drift.
6. Maintainer reviews, requests fixes if needed, and merges.

### 1.2 Maintainer-run additions

Maintainer-side corpus changes — the `seed-corpus.yml` workflow's monthly
schedule and on-demand (`workflow_dispatch`) refresh (see
[`corpus-refresh.md`](corpus-refresh.md)), ad-hoc UAT integrations, validator
updates — land on `develop` through an ordinary reviewed PR. There is no second
branch to sync: merging to `develop` is the acceptance step. `Validate Submission`
runs only for fork PRs, so a same-repository PR gets the `ci.yml` corpus checks
instead: inventory, rule data, compliance snapshot, `results-data/validate_corpus.py`,
and `scripts/validate_submission.py` over the PR's corpus diff, which refuses
symlinks, executable, hidden or non-data files under `results-data/bundles/` and a
deleted primary bundle whose same-stem companion remains and a newly added primary
bundle without its same-stem `.manifest.json`. That manifest requirement applies to
every PR into `develop`, seed PRs included, and to added bundles only: existing
bundles without a manifest stay as accepted and are not backfilled. Fork submissions
additionally pass `Validate Submission` with `--require-manifest`. A reviewer still
confirms that no file outside `results-data/` changes in a data-only PR.

#### Public deletion / privacy takedown (intentional path removal)

For a maintainer-approved removal from the public corpus, open a PR against
`develop` that is **deletion-only**: it may remove the affected primary bundle,
every same-stem `.manifest.json`, `.plans.json`, `.tuning.json`, and
`.applied.json` companion, and regenerate the inventory, but it must not add or
replace bundles. CI refuses a primary deletion while any of those companions
remains. PRs #1882 and #1940 are worked examples (they targeted the
former archive branch). During the A0 freeze, do not delete paths from
`develop`, except a wrong companion file under the standing release below; use
the presentation withdrawal and artifact-access suppression procedure below.

During the A0 migration freeze, privacy remediation, takedown, or mistaken
publication authorizes presentation withdrawal and artifact-access suppression,
not accepted-archive deletion:

1. Record the authorized withdrawal, affected public IDs, actor, reason, and time.
2. Carry the withdrawal into publication desired state, rebuild presentation without the
   affected rows, deploy, probe externally, and require an attested live receipt before
   reporting the takedown live.
3. Suppress accessible derived artifacts where the provider permits, without claiming
   that Git history or accepted source bytes were erased.
4. **Do not** delete a path from `develop` while the A0 freeze is
   active, except under the standing release for wrong companion files.
   One-maintainer takedown authority does not supersede the preservation floor.

Standing release: on 2027-01-01 the owner approved the
[results policy](adr/adr-results-policy.md), which removes companion files that
prove wrong, such as a query plan that does not match its run. Such a companion
and its manifest entry may be deleted without asking. The pull request names each
path and says what was wrong. The result, its timings and the rest of its
manifest stay. Every other deletion still needs its own release from the owner.

Irreversible source-byte erasure requires a separately approved incident plan that either
releases the applicable A0 preservation gate or explicitly supersedes it. That plan must
inventory Git history, workflow artifacts, caches, mirrors, and inventory consequences.
Only then may operators use a narrow reviewed deletion PR; a full-tree wipe remains
forbidden, and the deletion merge is never proof that public bytes are gone.

On 2026-11-21 the owner released the A0 deletion restriction for the 33 withdrawn TPC-DI
bundles listed in `results-data/CORPUS_NOTES.md`:
"I release the A0 deletion restriction for these 33 TPC-DI bundles; delete them as the item
says, and amend the runbook in the same PR to say this release exists". The release covers
only those 33 bundles and their sidecars. Every other path stays under the restrictions
above, and the rest of this runbook is unchanged.

On 2026-12-09 the owner released the A0 deletion restriction for one more TPC-DI bundle, the
superseded DuckDB scale factor 5 result
`results-data/bundles/tpcdi/duckdb/sf5/tpcdi_sf5_duckdb_20261208_042229_3b8904ad.json` and its
`.manifest.json`, on `develop` and on `published-results`: "I release the A0 deletion
restriction for this one bundle and its manifest: keep the develop deletion, open the
deletion-only published-results PR, and amend the runbook to record this release (as for the
33)". The `develop` deletion had already landed with the CustomerMgmt XPath fix, before the
release was given. This release covers only that bundle and its manifest.

On 2026-12-20 the owner released the A0 deletion restriction for five stale Polars TPC-H plan
paths, on `develop` and on `published-results`. For the four December companions, whose results
stay: `results-data/bundles/tpch/polars-df/sf0.01/tpch_sf001_polars_df_20261202_041731_10152ebd.plans.json`,
`results-data/bundles/tpch/polars-df/sf0.01/tpch_sf001_polars_df_20261206_070858_07e6939d.plans.json`,
`results-data/bundles/tpch/polars-df/sf0.1/tpch_sf01_polars_df_20261202_041503_b96766cf.plans.json` and
`results-data/bundles/tpch/polars-df/sf0.1/tpch_sf01_polars_df_20261206_064554_b12c174d.plans.json`:
"Yes. Release it for these companion paths on develop and published-results, record the release in
the runbook in the same PR, and open the deletion-only published-results PR." For the fifth, the whole
11 November result `results-data/bundles/tpch_sf01_polars_df_20261111_154204_3d7d3e84` (its `.json`,
`.manifest.json` and `.plans.json`): "Withdraw the whole 11 November result: bundle, manifest and
companion, as a deletion-only change under the same release." This release covers only those
paths.

On 2026-12-24 the owner released the A0 deletion restriction for twelve plan companions of
published Trino and DataFusion results, whose plans were wrong. The owner was asked "Release the
A0 deletion restriction for these 12 Trino and DataFusion plan files, on develop and
published-results?" and chose "Yes, release it for these 12 plan files on both branches
(recommended: the plans are wrong and can't be repaired)". The results and their timings stay;
only these companions, their manifest entries and the regenerated indexes change. Nine of the
twelve are on `published-results` and are removed from both branches. The three 17 December
companions (`40093193`, `680c7bdb`, `96acf4b3`) were only on `develop` and are removed there. The
paths:

- `results-data/bundles/ssb/datafusion/sf0.01/ssb_sf001_datafusion_sql_20261206_070712_19926ade.plans.json`
- `results-data/bundles/ssb/datafusion/sf0.1/ssb_sf01_datafusion_sql_20261206_064515_65ff8cdc.plans.json`
- `results-data/bundles/ssb/trino/sf0.01/ssb_sf001_trino_sql_20261206_071144_0d7f8ae7.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.01/tpch_sf001_datafusion_sql_20261202_042121_bf29d14c.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.01/tpch_sf001_datafusion_sql_20261206_064245_2f5029cd.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.01/tpch_sf001_datafusion_sql_20261207_195620_ca86d5fd.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.01/tpch_sf001_datafusion_sql_20261217_210957_40093193.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.1/tpch_sf01_datafusion_sql_20261202_041356_35023301.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.1/tpch_sf01_datafusion_sql_20261206_070906_48ce74b3.plans.json`
- `results-data/bundles/tpch/datafusion/sf0.1/tpch_sf01_datafusion_sql_20261217_211552_680c7bdb.plans.json`
- `results-data/bundles/tpch/trino/sf0.01/tpch_sf001_trino_sql_20261206_071102_c37840ec.plans.json`
- `results-data/bundles/tpch/trino/sf0.01/tpch_sf001_trino_sql_20261217_204009_96acf4b3.plans.json`

This release covers only those paths.

Fork submissions are validated by `Validate Submission`: a manifest is required, the
query list must be non-empty, and `summary.validation` must be `passed` with no failed
measurement evidence. Same-repository PRs run the `ci.yml` corpus checks described in
section 1.2. A scheduled corpus privacy scan runs in `nightly-v2.yml` (the
`t3:drift` job, step "Corpus privacy scan (develop results-data)"), and
`tests/unit/scripts/test_corpus_privacy_invariant.py` scans the whole corpus on every
code CI run.

### 1.3 Explorer publish path

The static Explorer at `benchbox.dev/results/` is built and deployed from
`BenchBox-dev/benchbox-site` by its `.github/workflows/deploy.yml`. The site takes the snapshot and
corpus from the certified core bundle (`site-inputs-<sha>`, built by `site-inputs.yml`) and builds the
UI from its own `explorer/` source. Change the Explorer app there by pull request.
`develop:results-data/` is the Explorer's only corpus source.

> **Curated-preview state:** this is a curated preview, not a broad leaderboard or full-cohort claim.
> Completion evidence must pin the release SHA, artifact digest, deployment
> ID, prior rollback target, deploy receipt, route/header checks, range
> reads, bundle privacy scan, and live custom-domain behavior. A develop
> checkout, manual workflow build, or local static server is not deployed-site
> evidence.

## 2. Maintainer Review Checklist

- For community PRs, accept only complete, non-empty benchmark runs with
  `summary.validation=passed`, plausible metadata, and timings.
- Reject any bundle that fails its applicable CI policy, omits required
  schema-v2 fields, or obviously misstates environment details.
- Reject or quarantine partial results whose cause is unknown or whose metadata
  would make them ranking-eligible.
- Confirm the bundle path and filenames are coherent with the existing corpus naming.
- Close stale contributor PRs after 14 days without response, with a short thank-you note.

Suggested review reply for missing fixes:

```text
Thanks for the submission. CI found issues we need fixed before merge. Please address the failing checks, rerun the local validation commands from the contributing-results guide (https://benchbox.dev/docs/contributing-results.html), and push an update to this PR.
```

## 3. CI Failure Triage

Use the exact validator output in `scripts/validate_submission.py` when replying so the
guidance matches the code.

- `Unsupported schema version`: the submitter exported an old result shape; ask them to rerun with a current BenchBox build.
- `Hash mismatch`: the bundle changed after packaging; ask them to rerun `benchbox submit`.
- `All query timings are 0ms` or negative durations: reject until the benchmark is rerun.
- `Unknown benchmark id` or `Unknown platform name`: verify whether this is a legitimate new surface before merging.
- Inventory drift: ask the contributor to run `uv run -- python scripts/generate_corpus_inventory.py --write` and recommit.

Never bypass red validation checks and merge anyway. If the validator is wrong, fix the
validator in a separate PR first.

## 4. Backfilling `corpus-inventory.json`

When a PR updates bundles but forgets the inventory:

```bash
uv run -- python scripts/generate_corpus_inventory.py --write
git add results-data/corpus-inventory.json
git commit -m "chore: refresh corpus inventory"
```

If you are fixing the contributor branch yourself, explain that in the PR before pushing.

## 4b. Corpus Path Privacy

Every JSON file under `results-data/` must be free of private absolute paths.
`tests/unit/scripts/test_corpus_privacy_invariant.py` scans the whole corpus on
every code CI run, not just the files a PR touched. #1467 cleaned the corpus;
this gate is what stops it regressing. A changed-files scan cannot do that job:
a bundle merged before the scan existed is invisible to it permanently.

The gate is marked `fast`, so it runs inside `code-test`, which
the `core` unit requires. A corpus-only diff still routes to `code-test`;
the same test file pins both facts so the gate cannot become decorative.

To re-migrate after importing legacy bundles:

```bash
uv run -- python _project/scripts/results_explorer_corpus_migrate.py
```

Dry run by default; add `--write` to apply. It reuses the canonical
`AnonymizationManager` and preserves values that are already public hashes, so
re-running it on the current corpus is a verified no-op (207 unchanged). It
writes an audit trail to
`results-data/bundles/path-privacy-migration.manifest.json` recording old/new
hashes and result IDs — never a private value.

Migrating rewrites `result_id` for every changed bundle. The Explorer derives
result IDs from the *published* bytes, so regenerate the inventory afterwards
(§4) and expect detail URLs to move.

## 5. Rolling Back a Bad Merge

First classify whether the merge introduced an accepted bundle. During the A0
freeze, an accepted bundle must remain in the corpus and remain recoverable.
For an accepted bundle, do **not** run `git revert`. Request presentation
withdrawal, deploy the suppression generation, and retain the accepted source
bytes. Removing those bytes requires a separately approved erasure exception and
evidence plan.

The reversing procedure below is reserved for a merge that changed only
unaccepted staging or non-corpus material, or for an explicitly approved erasure
exception. Use a fresh branch off `develop`, select the exact squash-merge commit
of the PR, and inspect it before reverting. Do not use `git log --merges` or
`git revert -m`.

```bash
PR_NUMBER=<develop-pr-number>
git fetch origin develop
git switch -c rollback-results origin/develop
BAD_SHA="$(gh pr view "$PR_NUMBER" --repo BenchBox-dev/BenchBox --json mergeCommit --jq '.mergeCommit.oid')"
git show --stat --oneline "$BAD_SHA"
git revert "$BAD_SHA"
```

Stop after `git show` unless the commit is the exact non-accepted change approved for reversal. Run `git revert` only after that check, then open the revert as a `develop` PR.

Then comment on the reverted PR explaining why reversal was permitted,
whether the material was broken or merely misleading, and whether a corrected
resubmission is welcome. Record the erasure approval when that exception was used.

## 6. Re-triggering an Explorer Rebuild

If the corpus is correct but the Explorer needs to rebuild, rerun the newest
`site-inputs.yml` run on `develop`, or dispatch the site repository's deploy:

```bash
gh run list --repo BenchBox-dev/BenchBox --workflow site-inputs.yml --branch develop -L 1
gh workflow run deploy.yml --repo BenchBox-dev/benchbox-site -f mode=redeploy
```

See the "Deploys" section of the site repository's `AGENTS.md` before
dispatching a deploy.

## 7. Data Locations

- Target branch: `develop`
- Corpus root: `results-data/`
- Bundles: `results-data/bundles/`
- Inventory: `results-data/corpus-inventory.json`
- Community sidecar: `<result>.manifest.json` (legacy `submission-manifest.json` is still accepted)
- Generated explorer read model: the `explorer/` member of the site-inputs bundle

The explorer pipeline treats sidecar presence as the trust-label contract for community
submissions.

The `published-results` branch is a read-only archive. Do not open PRs against it;
redirect any submission aimed at it to `develop`.

## 8. Code Locations

| Surface | Path |
| --- | --- |
| Submit CLI | `benchbox/cli/commands/submit.py` |
| Inventory generator | `scripts/generate_corpus_inventory.py` |
| Submission validator | `scripts/validate_submission.py` |
| Validation workflow | `.github/workflows/validate-submission.yml` |
| Explorer pipeline | `_project/scripts/explorer_pipeline/` |
| Contributor guide | https://benchbox.dev/docs/contributing-results.html |

## 9. Verification Commands

Run these locally before concluding the platform is healthy:

```bash
uv run -- python scripts/validate_submission.py results-data/bundles/
uv run -- python scripts/generate_corpus_inventory.py --check
uv run -- python results-data/validate_corpus.py
uv run -- python -m pytest tests/unit/scripts/test_validate_submission.py tests/unit/scripts/test_generate_corpus_inventory.py -q
make site-inputs SITE_INPUTS_OUT=/tmp/site-inputs
```

## 10. Escalation

Escalate when any of the following are true:

- The validator or inventory generator appears wrong rather than the submission.
- The docs workflow rebuild fails after a clean merge.
- A trust-label or visibility bug would publish misleading provenance.
- A rollback would remove more than the intended submission.
- The failure depends on infrastructure or GitHub permissions rather than repo code.

When escalating, link the relevant PR, the failing workflow run, and the exact file or
validator message that triggered the escalation.
