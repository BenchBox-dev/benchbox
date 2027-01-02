# Cutting a BenchBox release

BenchBox releases from `develop`, the default release line, in
`BenchBox-dev/BenchBox`, and from on-demand `release/X.Y.x` maintenance
lines (see "Maintenance releases"), the only other release line. A release is an
annotated `vX.Y.Z` tag on a commit of one of those branches whose `trunk.yml`
push run is green. Pushing the tag starts `.github/workflows/release-v2.yml`,
which admits the artifacts that run built, verifies them, publishes them with
attestations, and creates the GitHub release.
This guide is the maintainer runbook. The artifact, admission, and publishing
contract lives in [release-artifacts.md](release-artifacts.md); this guide does
not repeat it.

This flow releases the Python package. It does not publish `benchbox.dev`: the
site is built and deployed from `BenchBox-dev/benchbox-site` by its
`.github/workflows/deploy.yml`.

## The flow

```bash
make worktree-create BRANCH=chore/release-X.Y.Z
cd <the WORKTREE_PATH it prints>
make agent-write-preflight
```

Work in this order: early checks, the entry acceptance run, then pause merging,
prepare, and qualify the exact commit (steps 1 to 4). Once the entry run has
passed, announce the `develop` merge pause (see "The release merge pause"),
then run:

```bash
make release-prep VERSION=X.Y.Z
make release-check VERSION=X.Y.Z RELEASE_PRE_TAG=1
```

These steps are for tags on `develop`. Maintenance lines follow "Maintenance
releases", and a final that reuses its release candidate's evidence is
unchanged. Apply decisions 10–12 in the 2026-12-18 amendment of
[adr-dev-loop-v2.md](adr/adr-dev-loop-v2.md#amendment-2026-12-18-release-qualification-on-develop).
The release driver runs steps 1 to 8 and records the run links on the release's
tracker item; the owner sets the required scope, tags and approves.

Release work does not stop for an owner question. Put it to the owner without
blocking, record it on the tracker item it governs, and continue every step that
does not depend on the answer. An open decision blocks only the work it governs
([owner decisions](../agent/owner-decisions.md)).

1. *Early checks and entry.* Wait for the commit that completed the required
   work to pass `trunk.yml` and qualify as releasable. First dispatch the early
   checks on it:
   `gh workflow run uat-early-checks.yml --ref develop -f source_sha=<SHA>`.
   They build the release gate's container images and run the heaviest pandas
   and Dask cells under the release limits, and they are not release evidence.
   Fix any failure before spending a full run. Then, when no trunk UAT run is
   running or pending, dispatch trunk UAT with `source_sha` set to that commit.
   An eligible executed scheduled run counts toward the streak in
   step 4 but cannot replace this dispatch. Keep merges open until the entry
   run and the newest release canary are green. Starting preparation earlier
   requires an owner waiver; record the reason on the release item. The waiver
   does not start the merge pause earlier.
2. *Pause and preparation.* Pause merges to `develop` (see "The release merge
   pause" below). `release-prep` bumps the version markers, refreshes
   `uv.lock`, compiles the `changelog.d` fragments into the dated
   `## [X.Y.Z]` section and, for a final release, records that date in
   `RELEASE_DATES` (`benchbox/core/results/release_history.py`), which
   attributes results that record no version. Curate the section, commit the result as one pull
   request against `develop`, and merge it like any other pull request. See
   "Preparing and checking a release on develop". The publisher uses the
   `dist-artifact` of the commit's own `trunk.yml` run and never rebuilds, so a
   commit whose run failed, or was replaced by a newer push while waiting, cannot
   be released. `python3 scripts/release_releasable.py newest` names the newest
   commit that can.
3. *Candidate run and canary.* When the preparation commit's `trunk.yml` run is
   green, dispatch trunk UAT pinned to it:
   `gh workflow run trunk-uat.yml --ref develop -f source_sha=<preparation SHA>`.
   Dispatch only when no trunk UAT run is running or pending, so it starts at
   once: the workflow has one concurrency group, and a newer pending run
   replaces an older pending one. If the newest green canary on an ancestor
   would be older than 48 hours at the tag, dispatch the canary while the
   preparation commit is still the newest on `develop`, and lift the pause
   when the canary's checkout has recorded that commit; otherwise lift it once
   the preparation commit's `trunk.yml` run is green. A red canary on the
   preparation commit ends the candidate.
4. *Qualification.* Two consecutive executed green trunk UAT runs, the last
   one pinned to the candidate. Only runs whose tested commit is the candidate
   or one of its ancestors count, which is what the publisher reads; a red run
   on a later commit does not. A red run that counts resets the streak, and
   only the owner excuses one. Read each run's record and gate summary, not
   only the cell history, and watch dispatched runs yourself: the scheduled
   incident reporter does not report them.
5. *After a red candidate run.* The streak starts again: a new green entry run
   (on the candidate, or on the new tip if a fix was needed), then a green
   candidate run. A new run is a fresh dispatch, never a re-run of failed jobs.
   Dispatching an unchanged commit again after a red run needs the owner's
   approval. If `trunk-uat.yml` or `uat-bts-cache.yml` changed on `develop`
   since the candidate, a new run cannot be reused; prepare again at the tip.
6. *A failed candidate.* Fix on `develop`, run `make release-prep` at the tip
   under a new pause, and qualify from the start.
7. *While a candidate is open*, dispatch no run pinned to one of its
   ancestors: the publisher takes the newest run on any ancestor of the tag.
8. *macOS.* When bundled binaries changed, run the local checks in
   [tpc-binary-release.md](tpc-binary-release.md) ("Bundled binary checks")
   and record the result. macOS installs have no check, as the owner accepted
   on 2026-12-17.
9. Tag the merged `develop` commit with an annotated, PEP 440 tag and push it:
   `git tag -a vX.Y.Z <sha> -m "BenchBox X.Y.Z"` then
   `git push origin vX.Y.Z`. Use `VERSION=0.5.0rc1` and tag `v0.5.0rc1` for a
   TestPyPI rehearsal, then `VERSION=0.5.0` and tag `v0.5.0` for PyPI.
10. Follow the `release-v2.yml` run. It admits the trunk artifacts, runs the
    install matrix, checks the continuous UAT evidence and the fresh release
    canary (the full UAT runs only as the fallback when no qualifying evidence
    exists), waits for the `pypi` or `test-pypi` environment
    approval, publishes, and creates the GitHub release from the curated
    changelog section. Confirm the GitHub release, the PyPI version, and
    `gh attestation verify` as described in [release-artifacts.md](release-artifacts.md)
    before reporting the release complete.

Choose an unused version and resolve any existing `vX.Y.Z` tag before starting.
Never retag or force-push a published tag.

### The release merge pause

A tag needs a commit with no pending `changelog.d` fragments (see
`RELEASE_PRE_TAG=1` under "Preparing and checking a release on develop"). A
preparation pull request takes two to three hours to pass review and CI. A pull
request with a fragment that merges into `develop` in that window lands in the
preparation commit's tree uncompiled, so that commit cannot be tagged and
preparation starts again.

So every release, release candidate or final, has a merge pause on `develop`:

- It starts only after the entry run has passed. The release driver announces it
  to the working sessions and the owner before running `release-prep`, naming the
  version, the preparation branch and the end.
- The end is stated: the preparation pull request has merged and its `trunk.yml`
  push run is green (step 3 names the canary case), about three hours. Whoever
  set the pause lifts it and announces that.
- During it, only the preparation pull request and fixes for a red `develop`
  merge. The driver does not label, hold or close other pull requests on its
  own. A `no-auto-merge` hold or any other enforcement is applied by the owner,
  or through a mechanism the owner approved.
- If the trunk run of the preparation commit fails, the pause continues
  through the fix and the next preparation run.

### The site-inputs bundle of a release

The site documents a release from the certified `site-inputs-<sha>` bundle of
the release tag's commit. That bundle is produced when the commit is pushed to
`develop`: `site-inputs.yml` runs after the commit's green `trunk.yml` push run
and uploads the artifact with 90 days of retention. No step of the release flow
builds it, and the release carries no copy of it.

When the artifact has expired, or the tag commit never got one, rebuild it:

```bash
gh workflow run site-inputs.yml --ref develop -f core_sha=vX.Y.Z
```

`core_sha` takes a full or abbreviated commit SHA or a tag name. The run
resolves it to a commit, requires a successful `trunk.yml` push run on
`develop` for exactly that commit and records its numeric id as `certified_by`.
With no such run the build fails with `no successful trunk.yml push run on
<sha>`, and no certified bundle can be made for that commit by this route. For
a tag of the form `vX.Y.Z` the run also refuses a commit whose
`pyproject.toml` version differs, so the manifest `package_version` is the tag
without the `v`. The manifest `core_sha` is the resolved commit.

The bundle is built from a checkout of the target commit, using that commit's
own `scripts/site_inputs.py` and exporters, so `docs-data`,
`doc-contracts.json` and `repo-files.json` describe that commit as it exported
them then. Contract values that were wrong at the time stay wrong: the
v0.5.0 `doc-contracts.json` exports `num_queries` 17, 12 and 12 for
`tpcds_obt`, `write_primitives` and `transaction_primitives` and is
reproduced as is. A commit that predates the bundle contract cannot be rebuilt
because its own tooling cannot produce a bundle. The site accepts the result
when its current schema support covers the manifest schema of that commit's
exporter, which the site's `npm run docs:pin -- vX.Y.Z` checks.

`parent_core_sha` defaults to the first parent of the target commit with
`parent_source` `dispatch`; pass `-f parent_core_sha=<sha>` to choose another
ancestor. A targeted rebuild only uploads the artifact: it does not send the
`core-bundle` dispatch to the site, so the Results Explorer deploy is not
affected, and it never opens or closes the `site-bundle-failed` incident.

### The site deploy parity chain and its recovery

The site deploy refuses a bundle whose corpus differs from the deployed one
unless the bundle's `validator_parity` attestation covers the change since the
deployed core commit. The attestation records a `base`, the parent commit
the bundle was compared against. `site_inputs.py` runs `validator_parity.py`
from the bundle's own checkout with `--base-sha` set to that parent; the
script validates every submission bundle changed in `base...bundle core`.
The separate `corpus_validation` attestation validates the whole corpus at the
bundle core. `--base-sha` selects the diff range, not the
validator implementation.

The site accepts a `base` that equals the deployed `core_sha`, and also a
`base` that is a strict ancestor of it, provided the bundle's core commit is
the deployed commit or a descendant. The range `base..bundle core` then
contains `deployed..bundle core`, so every corpus change the deploy introduces
was validated; the only cost is revalidating bundles that are already live.
The site reads both ancestry facts through the core compare API and refuses
when the base is not an ancestor, when the bundle core is not a descendant,
or when either comparison cannot be read.

`site_inputs_parent.py` waits until no site `deploy.yml` run is in flight before
it reads the deployed core as the bundle's parent. If the previous bundle's
site deploy run has not been created yet at that moment, the bundle records an
older parent. With the ancestor rule that bundle deploys without action. The
site gate still refuses when the recorded base is not an ancestor of the
deployed core, for example after a deploy of a commit on another line, and the
run's message ends with the recovery command.

Rebuild the bundle with the deployed core as its parent:

```bash
gh workflow run site-inputs.yml --ref develop -f parent_core_sha=<deployed core_sha>
```

Take `<deployed core_sha>` from the `not the deployed <sha>` text of the
failed site run or from `npm run deploy -- deployed` in the site repository.
The commit must be an ancestor of the bundle's target commit; the run refuses
anything else. Use this only after a site run fails with
`validator_parity covers ...`; do not dispatch it to preempt a deploy that is
still running.

## Maintenance releases

A maintenance line ships a fix on an older minor without shipping everything on
`develop`, for example a security fix as `0.5.1` after `0.6.0` is out. Lines
are on demand: a `release/X.Y.x` branch exists only while that minor is
supported, and only the owner creates or deletes one (rulesets
`release-branches` and `release-branch-lifecycle` in
[repo-admin-settings.md](repo-admin-settings.md)).

Admission (`scripts/release_artifact_consumer.py`) accepts a tag only when its
commit is on exactly one protected line, `develop` or the `release/X.Y.x`
branch for the tag's `X.Y`, and that exact commit has a successful `trunk.yml`
push run on that branch with its `dist-artifact`. It refuses:

- a `vX.Y.Z` tag on a `develop` commit while `release/X.Y.x` exists;
- a tag for another minor on a maintenance branch (`v0.6.1` on `release/0.5.x`);
- a commit on both lines, or on neither;
- a commit whose trunk run is missing, failed, or ran on another branch;
- on a maintenance line: a tagged commit that is not a pull request merged into
  the line, a line that does not start from a final tag of its minor, a merge
  commit on the line, or a creation commit whose changes do not match the one
  `develop` snapshot it names (see "Branch rulesets — `release/X.Y.x`
  maintenance lines" in [repo-admin-settings.md](repo-admin-settings.md)).

`trunk.yml` runs on pushes to `release/**` as well as `develop`, so each
commit merged to a maintenance line gets its own trunk run and `dist-artifact`
on that branch. Only `develop` runs drive the develop-only consumers
(`trunk-red-disarm.yml`, `site-inputs.yml`); a red trunk run on a maintenance
line does not disarm other pull requests.

`release-canary.yml` tests the branch it runs on when that branch is a
`release/X.Y.x` line and `develop` otherwise. The schedule only fires on
`develop`, so a maintenance line needs a manual run:
`gh workflow run release-canary.yml --ref release/X.Y.x`. The run is judged on
the line like any other canary, and it opens no incident issue (those belong to
`develop`). `scripts/release_canary_freshness.py` takes the tag, finds the
protected line the tagged commit is on, and accepts only a canary run on that
same line: a `release/X.Y.x` canary never satisfies a `develop` tag or a tag on
another line, and a `develop` canary never satisfies a maintenance tag.

The review policy and both review callers gate `develop` and every `release/*`
line, so a pull request into a maintenance line reports `review-gate` like one into
`develop`. See the gate coverage note in
[repo-admin-settings.md](repo-admin-settings.md).

The procedure:

1. Confirm both rulesets are live with `scripts/ruleset_drift_check.py`. The
   legacy `release` branch and its rulesets are gone; Git cannot hold `release`
   and `release/X.Y.x` together, so none may be recreated.
2. The owner creates the branch as one commit on top of the `vX.Y.0` tag commit
   (or the newest `vX.Y.Z` tag of that minor). Because the `review` environment
   admits `release/*`, that commit must replace the tag's reviewer files with
   `develop`'s before any workflow can run on the branch: a tag that predates
   the pinned callers must not leave older reviewer code able to run with the
   App secrets. The script fetches `develop`, the release lines and the tag,
   builds the commit from the freshly fetched `develop` tip, records it in a
   `Develop-Source` trailer, and runs the line check on the result before
   anything is pushed:

   ```bash
   uv run -- python scripts/release_line_create.py --tag vX.Y.Z
   uv run -- python scripts/release_line_create.py --tag vX.Y.Z --push
   ```

   The first command only verifies; `--push` creates `release/X.Y.x`. The
   reviewer file set comes from `CREATION_REVIEW_PATHS` and the `review-*` and
   `oracle-*` workflows in `scripts/release_artifact_consumer.py`, the same
   constants admission checks, so the two cannot drift. The commit also carries
   the tests in `CREATION_REVIEW_TESTS`, which pin those files; without them
   the line's required CI runs the tag's older tests against develop's newer
   reviewer files and fails. It carries develop's landing tooling too, the
   files in `CREATION_LANDING_PATHS` and the tests in `CREATION_LANDING_TESTS`,
   so that `make pr-preflight`, `make pr-open` and `make pr-arm` accept
   `BASE=release/X.Y.x` on a line cut from a tag that predates that support.
   The carried recipes run inside the tag's own Makefile, so the tag must
   include `make/pr-landing.mk` and define the targets and scripts the recipes
   take from the tag: `changelog-check`, `docs-reference-inventory-check`,
   `scripts/changelog_fragments.py` and `python -m benchbox.utils.host_lock run
   --admit --guard`. A tag that lacks them gets a line whose
   `make pr-open` fails; check before creating the line. The tooling was
   exercised against `v0.5.1`. `verify-line` and admission check the reviewer
   files against `develop`, and the landing files against the lists the
   creation commit's `Develop-Source` tree declared, so a line made before a
   file joined the carry stays admissible. Admission on a tag runs the consumer
   in the tagged tree, which the creation commit does not carry, so it applies
   these checks only once the line has `scripts/release_artifact_consumer.py`
   from `develop` (step 3); run `verify-line` from `develop` before every tag.
   Only tooling is carried; the commit changes no product file and nothing the
   package ships.
   `tests/unit/scripts/test_release_line_carried_tests.py` fails when a test
   names a carried file and is neither listed there nor declared unrelated.
   Creation commits are immutable, so check the line again from `develop`
   after the push, and any time before a tag, without a tag in hand:

   ```bash
   uv run -- python scripts/release_artifact_consumer.py verify-line \
     --source . --branch release/X.Y.x
   ```

   `verify-line` fetches the hosted refs, applies the creation rules to every
   creation commit on the line, and requires every other commit to be a merged
   pull request; it skips only the rules that need the tag (the tagged commit
   being a merged pull request and the base tag being older than the release).
   When a line is recreated from a patch tag of its earlier copy, the new
   `Develop-Source` must be a descendant of (or equal to) every
   `Develop-Source` already on the line's earlier copy, so the reviewer files
   cannot move back past what the earlier copy carried.

   `release-branches` accepts this push because it does not enforce status
   checks or linear history on creation (see
   [repo-admin-settings.md](repo-admin-settings.md)).
3. If the tag predates maintenance-line support, the first pull request into
   the branch brings `.github/workflows/trunk.yml`, `release-canary.yml`,
   `ci.yml`, `release-v2.yml`, `scripts/release_artifact_consumer.py`,
   `scripts/release_canary_freshness.py` (and whatever they need) from
   `develop`; `ci.yml` accepts a `release/X.Y.x` base. The landing tooling
   needs no such step on a line made by `release_line_create.py`, whose
   creation commit already carries it. A line made before that commit carried
   the tooling, or a later fix to it, reaches the line the same way: the first
   pull request brings the `CREATION_LANDING_PATHS` files and
   `CREATION_LANDING_TESTS` tests from `develop`.
4. Land the fix by pull request into `release/X.Y.x`; the pull request
   squash-merges like any other. Branch the worktree from the line
   (`make worktree-create BRANCH=fix/<name> BASE=origin/release/X.Y.x`) and
   name the line in every close-out command:

   ```bash
   make pr-preflight BASE=release/X.Y.x
   make pr-open BASE=release/X.Y.x
   make pr-arm BASE=release/X.Y.x
   ```

   `pr-open` and `pr-arm` take `BASE` as `develop` (the default) or one
   `release/X.Y.x` line and refuse any other value, on a line made by
   `release_line_create.py`, whose creation commit carries the targets. Never
   open or merge a line pull request with raw `gh pr create` or
   `gh pr merge`: that skips the local review, the preflight receipt on the
   final head and the live arming checks. `pr-preflight` reads
   `BASE` as a ref, as before, and takes the branch names `develop` and
   `release/*` as the fetched `origin/<branch>`; it refuses nothing, and
   `pr-open` refuses a receipt that does not cover its base. `pr-open` takes the branch-point check, the
   changelog check, the preflight receipt and the local review against that
   line, opens the pull request into it, and arms it with the same `BASE`, and
   `pr-arm` runs its live checks (required statuses, stale base, review gate
   from the line's own policy) against the line. A pull request into a line is
   decided by a `review-gate` and `review-verdict` run dispatched on the line,
   which its `posting-check` jobs start themselves (see "Checks after the
   merge" in [review-v2.md](review-v2.md)); nothing is dispatched by hand.
   `READY=1 EVIDENCE=...` and `pr-ready` with `EVIDENCE` arm only `develop`
   pull requests. Arming still reads the trunk state of `develop`. Land the
   same fix on `develop` through its own pull request when `develop` has the
   defect too. Add a `changelog.d` fragment on each branch.
5. Prepare the release on the branch, as for `develop`: from a worktree on
   `release/X.Y.x`, `make release-prep VERSION=X.Y.Z` and
   `make release-check VERSION=X.Y.Z RELEASE_PRE_TAG=1`, committed as one pull
   request into the branch (`make pr-open BASE=release/X.Y.x`). The
   lock-revision baseline is the newest final tag
   older than `X.Y.Z`, so `0.5.1` compares with `v0.5.0` even when `v0.6.0`
   exists.

   A maintenance line keeps the SQLGlot wheel of its release tag. The
   upstream freshness check is skipped on `release/X.Y.x` (see the
   `release-check` description below), so a fix or prep pull request never
   moves `benchbox/_vendor/sqlglot.json`. The `Guard SQLGlot adoption on a
   maintenance line` step of `ci.yml` refuses a pull request into the line
   that changes the pin together with any file outside the adoption set. A
   line takes a newer wheel (for example to clear a security advisory) only
   through its own pull request that changes exactly what the delivery
   automation commits: the pin, the wheel archive, the license notice, the
   baseline identity, the `changelog.d/sqlglot-fork-<version>.json` fragment
   and any re-recorded corpus files. Its body must carry the translated-query
   report, generated by `uv run -- python -m
   scripts.sql_execution_gate.translation_report --before origin/release/X.Y.x
   --after HEAD --render`, and the step recomputes it and refuses a body that
   does not contain it. The step runs when the pull request is opened or
   pushed to; `ci-paths` does not re-run on a body-only edit, so the reviewer
   re-reads the body before arming. Security advisories stay enforced on the
   line.
6. Wait for the `trunk.yml` push run of the merged commit on `release/X.Y.x`:
   `gh run list --workflow trunk.yml --branch release/X.Y.x --event push`.
   `release_flow.py check --releasable-commit` and
   `scripts/release_releasable.py` look at `develop` only; admission is the
   check for a maintenance commit. Dispatch the line's canary on the merged
   commit (`gh workflow run release-canary.yml --ref release/X.Y.x`) and wait
   for it to go green; the release workflow requires a green canary at most 48
   hours old on an ancestor of the tagged commit.
7. Tag the commit with an annotated tag and push it. Rehearse with
   `vX.Y.ZrcN` first: it publishes to TestPyPI from the same checks. For the
   final tag, release UAT reuses the newest `vX.Y.ZrcN` evidence of the same
   version when every reuse condition holds, and otherwise runs the full
   three-stage UAT; a maintenance line has no other UAT evidence to fall back
   on. The GitHub release is created with `--latest=false`, so "Latest" keeps
   pointing at the newest minor, and PyPI resolves `pip install benchbox` by
   version, not by upload time.
8. Add the release's changelog section to `develop`. Open a pull request into
   `develop` that copies the `## [X.Y.Z] - <date>` section (print it from the
   tag with `python scripts/generate_changelog_entry.py --version X.Y.Z
   --print-section`) into `CHANGELOG.md` below every newer section and above
   the previous release of that minor, and adds
   `[X.Y.Z]: https://github.com/BenchBox-dev/BenchBox/compare/vX.Y.(Z-1)...vX.Y.Z`
   to the link list in the same position. Leave `[Unreleased]` alone. In the
   same pull request, copy the row `release-prep` added to `RELEASE_DATES`
   (`benchbox/core/results/release_history.py`), keeping the table in date
   order. The pull request is a `docs:` change and needs no fragment.
9. When the line is no longer supported, the owner deletes the branch:
   `git push origin --delete release/X.Y.x`. The tags stay.

## Release canary and ruleset drift

`release-canary.yml` runs daily and on manual dispatch. Scheduled runs execute
from the default branch, but the workflow checks out `develop` before running
release evidence and records that checked SHA in `release-canary-summary.json`.
Its credential-free non-fast suite is
`(slow or resource_heavy) and not (stress or live_integration)`. The same
workflow runs `scripts/ruleset_drift_check.py` against
`docs/internal/repo-admin-settings.md`, so ruleset drift turns the canary red
instead of silently invalidating release assumptions. The ruleset drift check
must use `RULESET_DRIFT_TOKEN`, a repository secret with enough ruleset
visibility to expose bypass actors; the default `GITHUB_TOKEN` is insufficient
for that part of the contract. The canary's `pypi-latest-installability` job
installs the newest published `benchbox` from PyPI, so a broken published
release is detected without waiting for the next release.

`release-v2.yml` requires a fresh canary: the newest `release-canary.yml` run on
an ancestor of the release commit must be green and at most 48 hours old. A
missing, red, or old run blocks the release; investigate the canary before
tagging. The 48-hour window matches the daily canary schedule with one missed
night of slack, so a release never rests on evidence older than two nightly
cycles. The refusal names the canary run, its URL and the dispatch command; to
get a fresh canary run `gh workflow run release-canary.yml --repo
BenchBox-dev/BenchBox --ref develop` (use `--ref release/X.Y.x` for a release
line), wait for it to pass, then re-run the release. The gate runs in the
`admit` job, whose `actions: read` permission lets the token list canary runs and
download their summary artifact. `release-v2.yml` also runs the ruleset drift check itself during
admission, so ruleset drift blocks publication regardless of the canary.

Stress tests, live cloud integrations, and long-running campaigns outside the
release UAT remain advisory until their credential, cost, and flake policies are
stable enough to make them release-blocking.

### GizmoSQL and Hardcharger live verification

`docker-integration.yml` is where the GizmoSQL and Hardcharger live suites
(`live_gizmosql`, `live_hardcharger`) run. Each starts a local server from the
pinned dev-group packages (`gizmosql`, `hardcharger`), so neither needs secrets
or cloud access; run one locally with `make test-live LIVE_PLATFORM=gizmosql`
or `LIVE_PLATFORM=hardcharger`.

- Pull requests start a job only when the PR changes that platform's adapter
  (including `gizmosql_*.py` and `hardcharger_*.py` helpers,
  `base/external_scan.py` for Hardcharger, and `base/arrow_ingest.py`,
  `base/duckdb_dialect.py` and `base/external_objects.py` for both), its live
  test files, or its pinned packages. `pyproject.toml` and `uv.lock`
  select a platform only when that platform's package and driver entries
  changed (the `validate-input` job compares the base and merge commit), so
  other dependency changes start nothing. A PR that touches only these files
  does not start the other Docker services.
- `workflow_dispatch` accepts `gizmosql` and `hardcharger` in `services`, and
  `all` includes them.
- A weekly schedule (Sunday 06:00 UTC) runs just these two; the daily schedule
  runs the other services.
- A job fails, rather than skips, when pytest reports any skipped test (a
  missing server package or driver) or no passing test.
- A job fails, rather than skips, when the Hardcharger server lacks a table
  format extension (`BENCHBOX_REQUIRE_LIVE_HARDCHARGER=1`, also set by
  `make test-live LIVE_PLATFORM=hardcharger`). The local-cluster tests
  (`live_hardcharger_cluster`) run as a separate step.
- A failing weekly run opens or updates `incident:docker-integration-live-red`
  through the workflow's `report` job; the daily services keep
  `incident:docker-integration-red`, so a partial run never closes the other
  cadence's incident.
- A PR that edits `docker-integration.yml` also starts both jobs.

None of these jobs is a required status check.

## UAT matrix campaign evidence

The three-stage UAT matrix runs hosted. On `develop` it runs continuously
through `.github/workflows/trunk-uat.yml`; a release checks that evidence, and
only the fallback described below runs the matrix inside `release-v2.yml`.
Running the
campaign locally is optional (run stage 2 after stage 1 completes, and stage 3
after stage 2 completes):

```bash
make uat-sweep CONFIG=tests/uat/configs/release-gate-01-native-dataframe.yaml
make uat-sweep CONFIG=tests/uat/configs/release-gate-02-docker-nonoltp.yaml
make uat-sweep CONFIG=tests/uat/configs/release-gate-03-docker-oltp.yaml
make uat-gate-check STAGE1=<run-dir> STAGE2=<run-dir> STAGE3=<run-dir>
```

### Release UAT in `release-v2`

A release does not run the UAT matrix in the normal case. Continuous UAT on
`develop` (`.github/workflows/trunk-uat.yml`, twice weekly on Monday and Thursday
at 17:00 UTC, skipped when nothing relevant changed) produces the evidence, and the release checks it. The
shard jobs below are the fallback that runs when no qualifying evidence exists.

One GitHub-hosted job stops at six hours and stage 1 alone needs more than that,
so each stage is split into shard jobs that run in parallel:

- `uat-stage1`, `uat-stage2`, and `uat-stage3` each run one matrix entry per
  platform group. A shard runs `make uat-sweep CONFIG=<stage config>
  PLATFORMS=<a,b>`, which narrows the config's platform set without changing
  its scales, per-cell timeout, validators, or floors.
- All three stages start once `admit` passes. Each shard is its own hosted
  runner, so shards share no Docker state, and one run reports every failure.
- Each shard uploads its run directory as `release-uat-<tag>-stage<N>-<shard>`.
- The `release-uat` job downloads every shard and runs `make uat-gate-check`
  with several run directories per stage. It is red unless the union of a
  stage's shard cells equals the stage's planned cells (nothing missing, nothing
  duplicated, nothing outside the plan), every shard is green with the same
  source commit and the admitted distribution digest, the cross-scale floor is
  met by the summed clean pairs of the stage's shards, and the Docker start
  ordering holds for stage directories that ran on the same host as the
  previous stage's shards. Each run records `[host] id=<hash>` (machine id plus
  `RUNNER_NAME`) in `uat_lifecycle.log`; a missing id counts as the same host.
- Every tag may reuse earlier UAT evidence through the `uat-reuse` job: first
  the newest qualifying trunk UAT run (see Trunk UAT below), then, for
  a final tag, its newest release candidate's run. The conditions are in
  [release-artifacts.md](release-artifacts.md). Anything that changes a guarded
  UAT input after the evidence run (see that page) sends the release back to
  the full stages; land an envelope fix on `develop`, dispatch `trunk-uat.yml`
  on that commit, and tag after it finishes. Trunk evidence is kept 90 days and
  a release candidate's shard artifacts 30 days. Tags on a `release/X.Y.x`
  maintenance branch have no trunk evidence and run the full stages unless
  their release candidate qualifies.
- Independently of UAT, `admit` refuses any tag unless the newest
  `release-canary.yml` run that tested an ancestor of the tagged commit
  concluded `success` and started at most 48 hours ago. A red, stale, missing or
  non-ancestor canary is named in the job summary; fix the canary (or wait for
  the next daily run) and re-run the tag.

The shard assignment is the `matrix.include` list of each `uat-stage` job.
`tests/uat/test_release_gate_shards.py` fails when a config's platform set and
its shards drift apart, so add a new platform to a shard in the same change that
adds it to a config group. Size a shard from measured per-platform time and keep
it well under six hours; the SQLite shard is the longest. To see what a shard
plans without running it:

```bash
make uat-sweep CONFIG=tests/uat/configs/release-gate-01-native-dataframe.yaml PLATFORMS=sqlite DRY_RUN=1
```

Locally, `make uat-gate-check STAGE1="<dir> <dir>" ...` accepts the shard run
directories of a stage, and a single unsharded run directory per stage still
works. See `docs/internal/uat-release-campaign.md` for campaign ordering and its
report checklist.

### Trunk UAT

`trunk-uat.yml` runs the same three stages and the same shard jobs twice weekly
on Monday and Thursday at 17:00 UTC against the trunk dist of the newest releasable `develop` commit,
skips a scheduled run when nothing the release UAT depends on changed since the
last run that executed shards, and defers while a `release-v2` run that is not a
probe is in progress. Change a platform's shard in `release-v2.yml` and `trunk-uat.yml`
together; `tests/unit/workflows/test_trunk_uat_workflow.py` fails when their
matrices differ. Its evidence is kept 90 days, and each run appends per-cell
results (terminal state, elapsed time, peak memory, failure signature, attempt)
to the history that `scripts/trunk_uat.py history` reads. Dispatch it with
`gh workflow run trunk-uat.yml --ref develop` after an envelope fix lands. The
rules, artifacts and the decision gate on runner cost are in
[Trunk UAT workflow reference](#trunk-uat-workflow-reference).

Each UAT stage matrix sets `strategy.max-parallel` (stage 1: 4, stage 2: 2,
stage 3: 3) in both workflows, so one release or trunk run holds at most nine
runners of the organization's 20-job limit and leaves room for pull request CI.
Shard contents, timeouts and conditions are unchanged. Expect a longer UAT wall
time: stage 1 runs its shards in waves of four, stage 2 in waves of two and
stage 3 in waves of three.

### UAT slice on pull requests (advisory)

The `UAT slice (advisory)` job in `ci.yml` runs stage 1 of the release gate for
`duckdb`, `sqlite`, `datafusion`, `clickhouse-local`, `polars-df`, `pandas-df`
and `datafusion-df` at scale 0.01 on a pull request to `develop` that changes a
path in the trunk UAT skip path set (`SKIP_PATHS` in `scripts/trunk_uat.py`).
It takes about 24 minutes on one runner. It is not required: no merge unit
needs it, so a red slice warns without blocking. Run the same slice locally
with:

```bash
make uat-sweep CONFIG=tests/uat/configs/release-gate-01-native-dataframe.yaml \
  PLATFORMS=duckdb,sqlite,datafusion,clickhouse-local,polars-df,pandas-df,datafusion-df SCALE_OVERRIDE=0.01
```

Before it was added, the slice was measured against two 17 December 2026
regressions: with #5126 reverted, the validator refused DataFrame `tpcds_obt`
results, and with benchbox-sqlglot 30.40.0.7, `clickhouse-local`
`read_primitives` failed. Making it a required check needs the G12
calibration records and an owner decision.

### Release probe

A change to the release workflow can be wrong in ways unit tests do not show: a
job skipped by an implicit `success()`, a condition that reads an output a
skipped job never wrote. The probe runs the real `release-v2.yml` job graph
and its real conditions without a tag and without publishing, so such a change
is exercised before it merges.

Start a probe from a branch (never from a tag):

```bash
gh workflow run release-v2.yml --ref <branch> -f tag=v0.0.0rc0 -f probe=reuse
gh workflow run release-v2.yml --ref <branch> -f tag=v0.0.0rc0 -f probe=fallback
gh workflow run release-v2.yml --ref <branch> -f tag=v0.0.0rc0 -f probe=guarded-change
```

`v0.0.0rc0` is the synthetic probe tag and the only tag a probe accepts. In
probe mode:

- `admit` skips the tag, ruleset, readiness and blocker checks, which need a
  real tag. It still runs the real canary freshness check; the probe supplies a
  fresh green canary for the probed commit through `scripts/release_probe.py`,
  so a regression in that check still turns the probe red. It then builds
  candidate and probe-version distributions the way the trunk producer does and
  admits the probe-version pair with a receipt the real verifier accepts.
- `uat-reuse` runs the real decision (`release_reuse_uat_evidence.py decide`)
  against synthetic GitHub data. `probe=reuse` offers a qualifying trunk UAT run
  and must reuse it; `probe=fallback` offers none and must fall back to the full
  UAT stages; `probe=guarded-change` offers a green, otherwise qualifying trunk
  run whose evidence commit predates a synthetic commit that changes a guarded
  input (`tests/uat/probe_guarded_change.txt`) and must refuse reuse, with the
  job summary naming that path, so the full UAT stages run.
- The UAT shard jobs are replaced by one stub job that writes shard evidence
  the real `make uat-gate-check` and `release_uat_evidence_check.py` accept for
  the admitted distribution digest (`scripts/release_probe_uat.py`). The
  `release-uat` job, its combined gate and the shard-result detector run
  unchanged, on the reuse path and on both full-UAT paths.
- `install-matrix` runs one `ubuntu-latest` Python 3.12 cell.
- `publish` and `github-release` do not run. `publish-probe` stages the
  admitted files, verifies `SHA256SUMS` and runs `twine check`. It has
  `contents: read` only, no environment, no `id-token`, no attestation and no
  upload step. `release-outcome` reads `publish-probe` in place of `publish`,
  so a probe whose dry run was skipped is red.

A probe aimed at a real tag, a probe from a tag ref, and a real release of
`v0.0.0rc0` all fail at the classification guard, before any gate or build step.
`scripts/release_probe_graph.py` evaluates the job conditions of the workflow
under every combination of job outcomes and fails if `publish` is skipped after
green gates, if `publish` runs after a red gate, or if any job that can publish
runs in probe mode; `tests/unit/workflows/test_release_v2_probe.py` and
`tests/unit/workflows/test_release_v2_probe_medium.py` pin the probe's
permissions and the issue-3947 graph shape.

`release-v2-probe.yml` runs on every pull request and is asynchronous: its job
`release-v2 probe dispatch` never waits for the probe runs, so it holds a runner
for minutes rather than for as long as the runs queue. When the pull request
touches `release-v2.yml`, `trunk-uat.yml`, `trunk.yml`, `release-uat-env`, the
probe workflow, `scripts/release_*.py`, `scripts/release_requirements.txt`,
`scripts/update_version.py`, `tests/uat/gate_summary.py`, `tests/uat/_cli.py`,
`tests/uat/config.py`, `Makefile`, `make/uat.mk` or a release-gate UAT
config (a rename counts under both its old and new path), it dispatches every probe variant
from the pull request branch and posts the required commit status `release-v2 probe`
on the head commit as `pending`, its description `Probe running: reuse=<id>;fallback=<id>;guarded-change=<id>`
recording the three run ids and its target URL the dispatch run. Otherwise it posts the
status as `success` ("No release input changed") at once. It runs on every pull request
from a branch of this repository so that the status can be required without leaving
unrelated pull requests pending. If a dispatch fails, or the job graph check fails, the
status is posted as `failure` carrying the error.

The job checks out the pull request head and, separately, the base commit
(`github.event.pull_request.base.sha`). The job graph check runs from the head so it
validates the head's `release-v2.yml`; the launch script
(`scripts.release_probe_launch`) runs from the base checkout. On `pull_request` the
workflow file, and so the token permissions, come from the merge ref, which carries the
base's posting contract; a head older than that contract would otherwise run a launcher
that posts check runs with a statuses-only token and get HTTP 403. A stacked pull
request whose base predates the contract runs the base's older launcher under the same
base's workflow, so the two still agree. `scripts/release_probe_verdict.py` needs no
such change: it runs in the `probe report` job of `release-v2.yml`, dispatched on the
branch, where the workflow and the script both come from the head. This removes version
skew only; a pull request can still edit the workflow file the merge ref supplies.

The required context is a commit status, not a check run, because GitHub files a check
run created with `GITHUB_TOKEN` into an arbitrary existing github-actions check suite of
the commit, and one filed in the `CI` workflow's suite is not counted by the ruleset (the
merge API answers 405 "Required status check is expected" although GraphQL reports it
required and successful). A commit status carries no suite, and has no `external_id`,
so the run ids live in the pending status description (about 100 of the 140 allowed
characters), the one place the report job and a re-run already read.

The last job of `release-v2.yml`, `probe report` (job id `report-probe`), settles
the status. It runs only in probe mode, with `if: always()`, after every other job, and
holds `contents: read`, `actions: read` and `statuses: write`; it cannot publish and
`scripts/release_probe_graph.py` enforces that it needs every other job, runs in every
probe outcome and never runs in a real release. (A `workflow_run` workflow cannot do
this: the variants are dispatched with `GITHUB_TOKEN`, so GitHub raises no
`workflow_run` event for them.) Each variant's report job reads the latest
`release-v2 probe` status on its head commit and acts only when it is `pending` and its
recorded ids include its run, then
judges the three runs by their substantive jobs, not by run status, which still reads
in progress while a report job runs. The current run is judged from its `needs`
results; every other recorded run is judged from the jobs the API lists for it, and
counts as finished once its `release outcome` job (the last substantive job, which
every other job precedes) and every non-report job have completed, or once the run
itself completed. When all three are finished the status is set: `success` ("Probe
passed") only if no substantive job in any run failed, was cancelled or timed out
(skipped jobs are fine), otherwise `failure` whose description names each failed variant and
its failing jobs, clipped to the 140-character limit, with the first failing run linked as
the target URL. While any substantive job is unfinished it changes nothing, the latest status
per context wins, and a status that is already `success` or `failure` is never overwritten
(it is re-read just before posting), so two reports finishing together reach the same
verdict and the second finds the status final. The logic lives in
`scripts/release_probe_verdict.py`. A run cancelled by a newer push settles the old
head's status as `failure`, which is harmless because only the current head counts.
Expect the status to stay pending for as long as the runs queue: under runner congestion
that can be hours, and waiting is the remedy; do not re-dispatch the probe. A pending
status records three distinct run ids and each must be a `release-v2.yml` dispatch at the
status's head commit, otherwise the status fails. Right after posting the pending status,
the dispatch job settles it itself if every recorded run has already finished.

Re-running the `release-v2 probe dispatch` job reconciles a status whose report job did
not settle it (for example because the report job itself failed): before dispatching,
the job looks for a pending `release-v2 probe` status as the latest on the head commit
that records run ids. If every recorded run has finished, by the same job-based rule, it
settles that status through the verdict code and exits without dispatching; if any is
still running it exits and changes nothing. When the latest status is already final, or
none exists, the job behaves as it always did: it dispatches the three variants and posts
a new pending status, so a deliberate re-run of a settled probe probes again.

The probe builds its own
distributions, so it does not execute the `dist-artifact` job of `trunk.yml`;
a drift test keeps the build and verification commands aligned.
A fork pull request's token cannot create commit statuses or dispatch workflows, so the
dispatch job runs only for branches of this repository. For a fork, a separate
`pull_request_target` job checks out only the base branch tip its workflow came from, reads the pull request's
changed files through the API and reports without dispatching: success when no release
input changed, failure when one did, because release inputs must be probed from a branch
of this repository. It never checks out or runs the fork's code.

## Trunk UAT workflow reference

`.github/workflows/trunk-uat.yml` runs the three release-gate UAT stages against
the trunk distribution of the newest releasable `develop` commit, twice weekly on
Monday and Thursday at 17:00 UTC and on demand. UAT is a continuous property of trunk: a release checks
the evidence of a trunk run instead of discovering UAT failures during the
release. It changes no stage config, timeout, memory limit, validator or floor;
it reuses the `release-uat-env` action, the `release-v2.yml` shard matrix and
`make uat-gate-check`.

### Which commit runs

`scripts/trunk_uat.py plan` selects the source commit with
`scripts/release_releasable.py` (see [release-artifacts.md](release-artifacts.md)):
the newest `develop` commit with a successful `trunk.yml` push run and a dist
artifact that passes admission selection. If none of the newest 40 qualifies,
the run fails with `no releasable commit among the newest 40 successful trunk
runs`.

A dispatched run can instead test a named commit through the optional
`source_sha` input (`gh workflow run trunk-uat.yml --ref develop -f
source_sha=<full SHA>`). `plan` uses that commit when
`scripts/release_releasable.py` accepts it and otherwise fails with `commit
<sha> is not releasable (<reason>)`, so a commit whose trunk run failed, that
has no dist, or that was not built on `develop` is refused by name. A pinned
run always executes; its summary reads `run: workflow_dispatch pinned to <sha>`.

`scripts/trunk_uat.py admit` downloads that commit's trunk dist, verifies the
artifact digest, producer receipt and bundled binaries, and writes an admission
receipt whose tag is `v<version of pyproject.toml at the commit>` and whose tag
object is the commit. That is the same directory shape `release_admitted_dist.py`
verifies, so the `release-uat-env` action installs the trunk dist unchanged. The
distribution is never rebuilt, and nothing is published.

### Deferral, skipping, and the baseline

`plan` makes one of three decisions. Every decision is written to the plan job
summary and the job outputs.

| Decision | Summary text | When |
| --- | --- | --- |
| defer | `deferred: release-v2 run <id> in progress` | A `release-v2.yml` run that is not a probe is not completed, for a scheduled or a dispatched run. A dispatched run counts as a probe once one of its probe-only jobs has started; a run that cannot be classified defers. |
| skip | `skipped: unchanged since <sha>` | Scheduled only: no path in the skip path set changed between the skip baseline and the source commit, and the baseline's evidence verifies. |
| run | `run: <reason>` | Everything else: dispatch, no baseline, a baseline that was not green, an unreachable baseline commit, a changed skip path, or baseline evidence that does not verify. |

Only the `schedule` event can skip. `workflow_dispatch` and any other trigger
always run unless deferred.

The skip path set is `GUARDED_TREES` imported from
`scripts/release_reuse_uat_evidence.py`, plus `benchbox`, `uv.lock`,
`.github/workflows/trunk-uat.yml` and `.github/workflows/release-v2.yml`.
`tests/unit/workflows/test_trunk_uat_workflow.py` fails if the set stops
covering the reuse guard. A path matches when it equals an entry or lies below
one.

The skip baseline is chosen from the earlier runs on the same branch that
executed shards: the runs that uploaded a `trunk-uat-record-<sha>` artifact,
among the newest 30 runs. It is the run that tested the newest commit, and the newest
such run when several tested that commit. So a run pinned to an older commit
never replaces a newer baseline, and a pinned run on a newer commit is the
baseline like any other run. A
run uploads that artifact only when at least one cell executed and the run was
not cancelled, so skipped, deferred, cancelled and zero-cell runs never become
the baseline. A scheduled run skips behind the baseline only when the baseline's
gate verdict was `green` and every job of that run succeeded; after a red or
partial baseline it runs again (`run: baseline run <id> at <sha> was not green
(...)`), so an unchanged red trunk never reports a green skip. A red run that
executed cells is still the baseline, and a green run clears it. An expired
artifact is ignored, so a baseline older than 90 days forces a run.

A green record alone does not allow a skip. The `plan` job also downloads the
baseline's artifacts and checks, for the latest attempt of that run:

- `admit`, the gate, the record job and every shard job in the matrix succeeded,
  with no job carried over from an earlier attempt.
- Each artifact belongs to that run, was uploaded after the attempt started, and
  the downloaded archive has the digest the artifacts API lists for it.
- The admitted distribution verifies and is the one the gate and every shard
  tested.
- Each shard ran exactly its planned cells, all passed, and its cell file matches
  the digest in the gate receipt.
- Each shard's validator rollup covers every result, has no error and meets the
  configured floor.

Anything missing, expired, unreadable or mismatched runs the matrix again, with
the reason in `run: evidence of baseline run <id> at <sha> could not be verified
(...)`.

A run that executed shards but kept no record still counts as the run that tested
its commit, unless it was cancelled, so a newer run like that executes again
(`run: baseline run <id> at <sha> kept no record`).

A skipped run finishes after the plan job. It starts no shard, so it ends in
minutes.

### Jobs

| Job | Purpose |
| --- | --- |
| `plan` | Decision above. Needs `actions: read` and the locked runtime dependencies to verify evidence. |
| `admit` | Trunk dist of the source commit, uploaded as `admitted-v<version>` for the action. |
| `images` | Builds every container image the gate builds from a Dockerfile (`uat-images.yml`); the shards need it. |
| `uat-stage1`, `uat-stage2`, `uat-stage3` | The same 16 shard jobs, matrices, timeouts and step definitions as `release-v2.yml`. A workflow test compares them with the live `release-v2.yml`. |
| `gate` | `scripts/release_uat_evidence_check.py` (every shard staged a run with attempted cells), then `make uat-gate-check` over every shard with the dist digest, as `release-uat` does. |
| `record` | Per-cell records, cost, and the zero-cell detector. Runs after a cancellation. |
| `report` | Schedule-only incident reporter (`incident:trunk-uat-red`) for failed or timed-out plan, stage, gate, or record jobs. |

Concurrency group `trunk-uat` queues a second run behind the first and never
cancels it, so runs never overlap. Each stage matrix sets `strategy.max-parallel`
(4 + 2 + 3 = at most 9 concurrent runners of the 20-job limit), leaving headroom
for pull request CI while running at 17:00 UTC on Monday and Thursday to stay out
of the heavily congested 02:00-08:00 UTC global GitHub Actions cron window.

### Evidence and history

Every evidence artifact name includes the source commit; those and the admitted
directory are kept 90 days. Uploads overwrite, so re-running only the failed jobs of a run replaces
the evidence of the shards that ran again and the gate sees every shard.

| Artifact | Contents |
| --- | --- |
| `release-uat-trunk-<sha>-stage<N>-<shard>` | The shard's `uat_*` run directory and `dist-digest.txt`. The `release-uat-<tag>-stage<N>-<shard>` naming of `release-v2` with the tag component `trunk-<sha>`, so the release evidence detector reads it unchanged. |
| `trunk-uat-gate-<sha>` | `uat-gate-summary.json` (the combined gate verdict) and `dist-digest.txt`. |
| `trunk-uat-record-<sha>` | `trunk-uat-record.json` and `cells-history.jsonl`. Present only for executed runs. |

`trunk-uat-record.json` binds the run to `source_sha` and `dist_digest` (the
SHA-256 of `dist-digest.txt`, the value passed to `uat-gate-check`) and records
the gate `verdict`, cell counts, per-shard state and hours, `runner_hours`,
`wall_hours`, and `over_gate`.

The per-cell history has two readable forms, both built from the shard evidence
the harness already writes. The artifacts of successive runs are the
append-only log.

`cells-history.jsonl` is one JSON row per executed cell (schema `1`):

- run: `run_id`, `run_attempt`, `event`, `source_sha`, `dist_digest`;
- cell: `stage`, `shard`, `platform`, `benchmark`, `scale`;
- result: `status`, `terminal_state`, `elapsed_s`, `peak_rss_gib` (from the
  `# UAT_PEAK_RSS_GIB` marker in the cell log, else null);
- failure: `failure_kind` and `failure_signature` exactly as the harness
  classified them in `cells.jsonl` (null for a passed cell);
- attempt: `attempt`, `retry_signature`, `retry_outcome`, `first_attempt_status`
  and `first_attempt_elapsed_s` from the infrastructure retry, with `attempt`
  1 when the harness wrote no retry.

On a partial re-run (only some jobs re-run) GitHub reports the latest
`run_attempt` for every job, so `run_attempt` in each row is the attempt whose
`run_started_at` precedes the shard job's `started_at`: the attempt that
actually produced the cell. `record.json` adds `partial_rerun` and
`carried_over_shards` (shards whose results predate the latest attempt).

Print the rows of the newest executed runs, newest first:

```bash
uv run -- python scripts/trunk_uat.py history --branch develop --run-limit 30
```

Python callers use `scripts.trunk_uat.history_rows(branch=..., run_limit=...)`.

`scripts/uat_rubric.py` reads a directory of run directories instead. Download
the shard run directories of the newest executed runs into that layout
(`<run id>-<sha prefix>/stage<N>-<shard>/cells.jsonl` and the rest of the run
directory) and point the rubric at it:

`fetch-runs` is also the way to get shard evidence for any audit of recent runs (`--branch` selects the branch);
do not download and unzip the run artifacts by hand.

```bash
uv run -- python scripts/trunk_uat.py fetch-runs --output ~/trunk-uat-history --run-limit 30
uv run -- python scripts/uat_rubric.py --history-dir ~/trunk-uat-history --output-dir ~/trunk-uat-rubric
```

### Failure detectors

- The `record` job fails the run with `zero cells executed: <n> shard evidence
  directories held no cells.jsonl rows (<job results>)` when no shard reported a
  cell, including when `admit` failed and no shard ran. Such a run is not a
  baseline and uploads no record artifact.
- The `gate` job fails unless every shard job succeeded and the combined gate is
  green.
- The `record` summary prints `DECISION GATE` when a run used more than 30
  runner-hours or a shard ran longer than 6 hours. Stop and take the numbers to
  the owner before the schedule continues.

### Interaction with `release-v2`

A `release-v2.yml` run that is not completed and is not a probe defers trunk UAT (above). When a
real release (not a probe) falls back to the full three-stage UAT because no
trunk evidence qualifies for reuse, the `cancel in-progress trunk UAT` job runs
before the UAT stages start and cancels every unfinished `trunk-uat.yml` run, so
the two never contend for runners. It is the only `release-v2.yml` job with
`actions: write`, probe runs never cancel, and a failed cancellation does not
block the stages. The same command can be run by hand with a token that has
`actions: write`:

```bash
uv run -- python scripts/trunk_uat.py cancel --reason "release-v2 run <id> full UAT fallback" \
  --summary "$GITHUB_STEP_SUMMARY"
```

The command records the cancelled run ids in the job summary. The cancelled
run's `record` job still runs and records
`cancelled: release-v2 run <id> in progress (full UAT fallback)`; a cancelled run
is never a skip baseline.

A release reuses a trunk UAT run only when every shard, `gate` and `record` job
of the run's latest attempt succeeded and started after that attempt's
`run_started_at`. Re-running only the failed jobs of a run mixes attempts (GitHub
reports the latest `run_attempt` for the kept jobs too), so the run is refused
as partially re-run, naming the re-run and kept jobs, and the
release runs the full UAT; re-run all jobs to produce reusable evidence. The
newest completed trunk UAT run that executed cells for an ancestor of the tagged
commit decides, and no older trunk run is used after it. When that run is red (a
non-success conclusion, a job that did not succeed in its latest attempt, or
evidence for more than one source commit) or cannot be evaluated because a
GitHub read failed, a final tag also skips the release
candidate fallback and runs the full UAT. When that run is green but does not
match the tag (changed guarded inputs, `uv.lock`, `trunk-uat.yml` or
distribution, or expired artifacts), a final tag may still reuse its release
candidate run.

### Operating it

Run it now on `develop`, on the newest releasable commit or on a named one:

```bash
gh workflow run trunk-uat.yml --ref develop
gh workflow run trunk-uat.yml --ref develop -f source_sha=<full SHA>
```

Calibrate a change to the workflow on a branch before it merges: add a temporary
`push` trigger for that branch, push, and record the run's wall time,
runner-hours and per-shard state from the `record` job summary. Remove the
trigger before the pull request. A push run executes unconditionally, uploads
evidence on the branch, and is never the baseline of a `develop` run. A workflow
test fails if the final file has any trigger other than `schedule` and
`workflow_dispatch`.

Rollback: revert the commit that added `trunk-uat.yml`. `release-v2.yml` keeps
its own full-UAT fallback and does not depend on this workflow.

## UAT gate-tuning rubric

The owner approved a standing rubric on 2026-11-05 so that envelope tuning no
longer needs an owner interrupt. This page describes what is automated, what is
still the owner's decision, and how to run each part. The release campaign
procedure is in [UAT release campaign](uat-release-campaign.md).

### What the rubric allows

| Situation | Action | Who decides |
| --- | --- | --- |
| A cell fails only with an infrastructure signature | One automatic retry in the same shard | Automatic |
| A cell's infrastructure-failure rate exceeds 20% over its last 10 runs and another scale of the same platform x benchmark stays gated | Add a runtime envelope entry for that cell | Any maintainer, from the generated proposal |
| That cell is the last gated scale of its platform x benchmark | Never pruned; file a tracker item | Maintainer |
| A cell's only failures in history were infrastructure failures | Proposed for the drop list | Owner, through the choice dialog |
| Product failure: wrong results, validation failure, crash | Never retried, never pruned | Not applicable |
| Anything else (platform-wide exclusion, any drop-list removal) | Owner decision | Owner |

The rubric never changes a timeout, memory limit, validator setting or floor.
`python -m tests.uat.config_guard --base <ref>` compares those values in
`tests/uat/configs/` and `docker/` against a git ref and fails on any
difference; run it against `origin/develop` before opening a PR that touches
UAT.

Harness statement settings are a fourth lever. A setting in
`benchbox/platforms/clickhouse/statement_settings.py` that lets a UAT cell
pass changes what the cell measures just as a timeout or memory change does, so
it needs the same evidence: a measured capacity failure at vendor defaults
within the documented budget (8 GiB engine memory, 1200 s cell), recorded with
the engine version, the error code and the run id. Speed is never a reason; a
slower query that fits the cell stays at defaults and the slowdown belongs in
the results. See
[ClickHouse vendor defaults](../../_project/decisions/clickhouse-vendor-defaults-2026-12-11.md).

### Failure signatures

`tests/uat/failure_signature.py` classifies a failed cell.

| Kind | Signature | Evidence |
| --- | --- | --- |
| Infrastructure | `timeout` | The cell hit `per_cell_timeout_s` |
| Infrastructure | `memory` | The cell was killed (exit 137 or -9): the per-cell memory cap or the OOM killer |
| Infrastructure | `download_error` | `DownloadError` or `download failed after` in the failure output, with no failed queries |
| Infrastructure | `singlestore_1712` | SingleStore error 1712 in the failure output, or in every failed query's error |
| Product | `query_failure` | A failed query whose error is not 1712 (a mix of 1712 and other errors counts here) |
| Product | `validation_failure` | Result or schema validation failed, or the validator rollup reports an error |
| Product | `crash` | Any other non-zero exit |

A cell is infrastructure-only when its single failure matches an
infrastructure signature and carries no product evidence. Everything else is a
product failure.

### Automatic retry

A release-gate config enables the retry with
`execute.infrastructure_retry_job_budget_s`, the execute phase's share of the
job time in seconds. The three release-gate configs set it to 19800, which
leaves 15 minutes of the 345-minute step limit for validate, package and
report. A config without the key never retries.

- A failed cell whose signature is infrastructure runs once more with the same
  arguments, the same timeout and the same memory limit.
- No retry starts when the remaining budget is below `per_cell_timeout_s` plus the 60-second outside-kill margin
  (`runner.outside_limit_s`), the longest a cell can run before the runner kills it; the skipped retry is recorded.
- The cell passes only if the retry passes. A second infrastructure failure
  fails the cell, and a product failure is never retried.
- The cell row in `cells.jsonl` records `attempt`, `retry_signature`,
  `retry_outcome` (`retry_passed`, `retry_failed` or
  `skipped_insufficient_time`) and the first attempt's status, log and elapsed
  time. The first attempt's log stays beside the retry's.
- `uat_gate_summary.json` carries `infrastructure_retry` with `triggered`,
  `retried`, `retry_passed`, `retry_failed`, `skipped_insufficient_time` and
  `retried_by_signature`. Zeros are a valid result. The `singlestore_1712`
  count is the per-run retry count that `singlestore-tpchavoc-10v8-memory`
  needs: error 1712 stays retryable only until that item is done, because it may
  be a plan defect.

### Pinned images

Every image in `docker/**/docker-compose*.y*ml` carries an `@sha256` digest. A
service that builds a local image pins the base image in its Dockerfile
instead. `tests/uat/image_pins.py` rejects floating references, and the
repository test `test_every_uat_compose_image_in_the_repository_is_pinned`
runs it:

```bash
uv run -- python -m tests.uat.image_pins
```

To bump an image, resolve the tag to its index digest and change the reference
in one commit:

```bash
skopeo inspect --raw docker://<image>:<tag> | shasum -a 256
```

Keep the tag next to the digest so the version stays readable. Revert a single
image by reverting its line.

### History reports

`scripts/uat_rubric.py` reads trunk UAT history and writes two reports.
History is a directory of run directories, each holding `cells.jsonl` and
`uat_gate_summary.json` (and `validator_rollup.tsv` when present), for example
the downloaded `release-uat-*` shard evidence artifacts. Dry runs are ignored.

```bash
uv run -- python scripts/uat_rubric.py --history-dir <dir> --output-dir <dir>
```

`uat_rubric_proposals.json`:

- `proposals`: cells above the threshold with another scale still gated. Each
  has an `envelope` with `reason_line` and `evidence_line`, which paste into
  `_RELEASE_GATE_RUNTIME_ENVELOPES` and `_RELEASE_GATE_RUNTIME_ENVELOPE_EVIDENCE`
  in `tests/uat/compatibility.py`, and a `tracker_item` draft.
- `tracker_item_suggestions`: flaky cells that are the last gated scale. Fix the
  infrastructure instead of pruning.
- `held_for_product_signal`: flaky cells that ever failed with a product
  signature; they are not proposed.
- `red_shards`: how many red shards there were and how many carried a product
  signature, for the dashboard.

`uat_signal_record.json`:

- `cells`: per cell, the runs, the passes and the product and infrastructure
  failures by signature. `defect_classes_caught` lists the product signatures
  the cell has ever caught.
- `drop_list`: cells with at least one infrastructure failure and no product
  failure over at least 10 runs, status `proposed_for_owner_review`. Present
  the first real drop list to the owner through the choice dialog before
  dropping any cell. Last gated scales appear under `kept_last_gated_scale`.

Window, threshold and minimum history are the `--window`, `--threshold` and
`--min-runs` options; the defaults are the rubric's 10 runs and 20%. A cell with
fewer runs than the window is not judged. An absorbed retry counts as an
infrastructure failure of that run. A cell is gated when the release-gate stage
configs (`--stage-config`) still enumerate it.

### Filing rubric items

Tracker items filed from these reports use the title prefix `UAT envelope:` and
list `uat-rubric` among their links, so the dashboard can count them. The
`tracker_item` drafts in the proposals report already follow that shape.

### Dev-loop dashboard

`scripts/dev_loop_dashboard.py` writes one Markdown report for a date window from the
read-only GitHub API, the trunk UAT record artifacts and the tracker index. It
sets each dev-loop v2 target next to its baseline in
`_project/archive/dev-loop-v2/baseline.md` and adds the per-cell infrastructure-failure
rate, the trunk UAT run history, the share of red shards with a product signature, the
release lead time and the open `UAT envelope:` process blockers.

```bash
uv run -- python scripts/dev_loop_dashboard.py --days 30 --output /tmp/dev-loop-dashboard.md
uv run -- python scripts/dev_loop_dashboard.py --since 2026-11-01 --until 2026-11-08 --output /tmp/week.md
```

The token comes from `GITHUB_TOKEN`, `GH_TOKEN` or `gh auth token`. The `Dev-loop dashboard`
workflow runs it every Monday and uploads the report as the `dev-loop-dashboard-<run id>`
artifact; dispatch it with a `days` input for another window.

## Release notes from fragments

Each pull request that changes user-visible behavior adds one
`changelog.d/<branch>.json` fragment (`make changelog-entry`; schema and
rendering in `scripts/changelog_fragments.py`). `[Unreleased]` stays empty.
Write for users, not contributors: include only changes a user would notice.
Fragments render under `Before you upgrade`, `Added`, `Changed`, `Fixed`,
`Security` and `Documentation`, in that order; behavior changes carry `BREAKING:`.

`make release-prep VERSION=X.Y.Z` compiles the fragments with
`scripts/generate_changelog_entry.py --compile-fragments`:

1. Every fragment is validated first. An invalid one aborts the run with a
   path-specific error before any file, fragment or version marker changes.
2. The starting draft is the existing `[X.Y.Z]` body on a re-run, otherwise the
   body of the newest pre-release section of the same base version (for example
   `[0.5.0rc1]` when preparing `0.5.0` or `0.5.0rc2`), otherwise empty.
3. User entries are appended under the six canonical headings: into a heading
   that already exists, or into a new heading created in canonical order. A
   heading is never duplicated.
4. `## [X.Y.Z] - DATE` is written directly below the empty `[Unreleased]`, and
   the pre-release sections that were folded in are removed.
5. Compare links are updated. A pre-release adds `[X.Y.Z]` (previous final tag
   to the pre-release tag) and leaves `[Unreleased]` at the previous final tag.
   A final release drops the folded sections' links, adds `[X.Y.Z]`, and points
   `[Unreleased]` at `vX.Y.Z...HEAD`, which is what the published-release
   accounting check expects.
6. Every consumed fragment, user and internal, is deleted. Git history is the
   archive.
7. A worksheet (file, pull request, category, tags), the bullet and line counts
   against the 45/160 ceilings, and a coverage report are printed. The coverage
   report lists `feat`, `fix` and `perf` squash commits on `develop` since the
   commit that added the previous final release's changelog section that added
   no fragment, so a missing entry is a visible decision.

Re-running prep appends fragments added since the last run to the existing
`[X.Y.Z]` section and keeps its date; with no fragment pending the file is left
unchanged byte for byte. A non-empty `[Unreleased]` section aborts the compile.
The curation gate still enforces the length half of the standard: at most 45
bullets and 160 lines, no trailing `(#NNNN)` references, and no duplicate `###`
headings. A longer section means entries need merging or trimming, not a way
around the gate.

## Changelog merges

Each pull request adds its own `changelog.d/<branch>.json` file, so two
branches never edit the same lines and a merge or rebase cannot conflict on
release notes. `CHANGELOG.md` is edited only by `make release-prep`, which
compiles the fragments. GitHub's server-side merge ignores local merge
drivers, which is why the repository does not rely on one.

The `ci-paths` job runs `scripts/changelog_fragments.py check` on every pull
request. It fails when `[Unreleased]` holds any text, and when a pull request
that changes shipped paths (`.github/changelog-paths.txt`) with a user-facing
title adds no fragment. Release preparation pull requests are exempt from the
entry requirement. The fragment schema limits are 2000 characters for entry
text and 600 for each detail line.

## Preparing and checking a release on develop

`release-prep` and `release-check` prepare release content in an ordinary pull
request against `develop`. The publisher is `.github/workflows/release-v2.yml`;
see "The flow" for tagging.

The `install-matrix` job of `release-v2.yml` installs the admitted wheel on
Ubuntu and Windows and runs `scripts/smoke_sqlglot_runtime_install.py`
against it. That script installs the wheel beside public `sqlglot`, checks that
`benchbox._vendor.sqlglot` loads from the bundled zip, translates SQL, stays
separate from the public `sqlglot`, and leaves the public package intact after
`benchbox` is uninstalled. Dispatch `windows-fast.yml` on a branch to run the same
script on `windows-latest` before tagging.

The bundled SQLGlot is the wheel zip `benchbox/_vendor/benchbox_sqlglot-<version>-py3-none-any.whl.zip`, described by
`benchbox/_vendor/sqlglot.json`. Its files are inside the zip, so `benchbox/_vendor/sqlglot/<file>` does not exist on
disk; read one with `unzip -p benchbox/_vendor/benchbox_sqlglot-*.whl.zip benchbox/_vendor/sqlglot/<file>`
(for example `dialects/duckdb.py`).

Windows verification of the zip-loaded runtime: the script passed on
`windows-latest` with Python 3.12 in `windows-fast.yml` run 40504950564
(installed wheel, bundled import from the zip, translation, coexistence with
public `sqlglot`, uninstall). No path-separator or zipimport change was needed.

```bash
make release-prep VERSION=X.Y.Z
make release-check VERSION=X.Y.Z [BASE_REF=<immutable-predecessor-sha>] [RELEASE_PRE_TAG=1]
```

`release-prep` runs `scripts/update_version.py` (`pyproject.toml`,
`benchbox/__init__.py` and the documentation release markers), then `uv lock`
and `uv lock --project` for every `_project/*/uv.lock` that records a `benchbox`
package, then `scripts/generate_changelog_entry.py --compile-fragments`, which
builds the `[X.Y.Z]` section from `changelog.d` (see "Release notes from
fragments"). Every fragment is validated first. When the assembled section
would exceed the curated bullet limit (45), `release-prep` fails before
writing or bumping anything, prints the bullet count and the limit, and writes
the assembled draft body and the fragment worksheet to
`benchbox-X.Y.Z-changelog-draft.md` and `benchbox-X.Y.Z-changelog-worksheet.txt`
in the system temporary directory. Curate the draft into a section body (the
`###` groups and bullets, no `## ` header) outside the repository and rerun
with `make release-prep VERSION=X.Y.Z SECTION_FILE=<curated file>`. With
`SECTION_FILE`, the file is checked against the same curation limits as
`release-check` before anything changes, then becomes the `[X.Y.Z]` body; the
fragments are deleted, the compare links are updated, and the version bump and
relocks run as usual. `release-check` names any `_project/*/uv.lock` whose
`benchbox` version differs from `VERSION`.
Commit the changed files, including the deleted fragments, as one PR.

Before a minor release, the owner re-reads the vendor terms recorded in
[`results-vendor-publication-terms.md`](results-vendor-publication-terms.md)
and updates the record where a vendor's text or date changed. The owner also
re-reads it whenever a vendor in the published corpus announces new terms.

Users install the newest `benchbox-datagen` release in the range that
`pyproject.toml` allows, not the locked one. Before a release, check that this
version has scale evidence, or row-count checks are skipped at the larger
scales:

```bash
uv run -- python _project/scripts/record_datagen_scale_evidence.py --release <newest> --check
```

If it names missing benchmarks, dispatch `datagen-contract.yml` with that
release. After it passes, record TPC-H and TPC-DS with `--apply`. Add TPC-DS OBT
and Vector Search by hand, with the source proof that
`docs/internal/adr/adr-benchbox-datagen.md` asks for. Do the same after every
library release, so that `develop` is always ready.

`release-check` (`scripts/release_flow.py check`) exits non-zero and lists every
problem it finds. It verifies that:

- the version in `pyproject.toml`, `benchbox/__init__.py`, the documentation
  markers, and the `uv.lock` package entry equals `VERSION`;
- `CHANGELOG.md` has a dated, curated `## [X.Y.Z]` section;
- the `uv.lock` schema revision was not downgraded
  (`_project/scripts/check_uv_lock_revision.py`);
- no capped dependency reached its bound
  (`scripts/check_dependency_bounds.py --fail-on=cap-reached`);
- the bundled SQLGlot runtime is based on the newest upstream release
  (`scripts/check_sqlglot_upstream_freshness.py`), allowing a 72-hour grace
  period. The grace period starts at the commit date of the oldest upstream
  tag newer than the runtime's base (upstream uses lightweight tags, so the
  commit date is the only date available). A later upstream tag does not
  restart it; adopting any newer tag moves the base and so starts a new one.
  During the grace period the check passes with a warning that names the
  base tag, the oldest newer tag, its commit date and when the grace period
  ends (UTC); in GitHub Actions the warning is a `::warning::` annotation on
  the run. From the end of the grace period the check fails, saying when it
  ended, until the fork is refreshed and the new wheel adopted (see
  `downstream/MAINTAINING.md` in `BenchBox-dev/benchbox-sqlglot`). The check
  reads the commit date with a shallow `git fetch` of the tag, so it needs no
  GitHub token; if the date cannot be read, the check fails. A commit date in
  the future counts as the time of the check. Releases follow the same rule:
  `release-v2.yml` can ship a runtime whose base is up to 72 hours behind
  upstream. If a refresh must be deferred beyond the grace period, add a
  waiver for exactly the newest tag to
  `scripts/sqlglot_refresh_waiver.json` with `tag`, `reason`, `approved` and
  `expires` (at most 31 days after approval); the owner reviews it like any
  release-enforcement change. A valid waiver for the newest tag passes the
  check with or without the grace period. The check needs network access to
  the upstream repository and fails when it is unreachable. The pull request check runs it
  only when the pull request changes the release identity (version markers or
  the `[X.Y.Z]` changelog section) or edits the check itself
  (`scripts/check_sqlglot_upstream_freshness.py`,
  `scripts/sqlglot_refresh_waiver.json`); a pull request that only edits other
  release enforcement files (`Makefile`, `ci.yml`, the other check scripts) passes
  `SKIP_UPSTREAM_FRESHNESS=1` so an upstream SQLGlot release cannot block
  unrelated merges. `release-v2.yml` still runs the check unconditionally on
  `develop`. A `release/X.Y.x` maintenance line is exempt: `release-check`
  takes the protected line of the checkout (`RELEASE_LINE`, set by `ci.yml`
  from the pull request base and by `release-v2.yml` from the line the tag is
  on) and skips the freshness check without asking upstream, so the line keeps
  the wheel of its release tag. The advisory check below is not exempt.
- the bundled SQLGlot runtime carries no published security advisory
  (`scripts/check_sqlglot_advisories.py`, `make sqlglot-advisory-check`).
  `pip-audit` and other package scanners only see declared requirements, and
  SQLGlot ships inside `benchbox/_vendor`, so this check derives the upstream
  version from `benchbox/_vendor/sqlglot.json` (`<upstream X.Y.Z>.<fork
  revision>`) and queries the OSV database for it. A matching advisory, or an
  unreachable database, fails the check. The release owner acts on a failure:
  refresh the fork onto an upstream release that fixes the advisory and adopt
  the new wheel; there is no waiver and no grace period. It runs wherever the freshness check
  runs. `SKIP_UPSTREAM_FRESHNESS=1` skips both checks in `make release-check`
  because both need network access. A pull request that edits
  `benchbox/_vendor/sqlglot.json` or the advisory check re-runs it.
- with `RELEASE_PRE_TAG=1` (`release_flow.py check --pre-tag`), no
  `changelog.d/*.json` fragment is pending. The pull request check passes it
  only when the pull request changes the release identity: a version marker,
  the lock package version, or the creation or removal of the project
  version's changelog section (`release-identity-changed`, reported by
  `release_flow.py select` separately from enforcement-file changes; editing an
  existing section or the lock schema does not count), which is the check that
  stops a release preparation pull request from merging to `develop` with
  fragments left uncompiled. `release-v2.yml` tags merged `develop` commits, so
  its tag-time `release-check` passes the flag and refuses to publish a tag
  whose tree still carries a fragment, for example one merged after the
  preparation pull request. A default `release-check` passes while fragments
  are pending.
- with `release_flow.py check --releasable-commit <sha>` (not reachable through
  `make release-check`), `<sha>` has a successful `trunk.yml` push run on
  `develop` and an unexpired dist artifact, judged by the same producer
  selection admission uses. When it does not, the check fails with the reason
  and names the newest develop commit that is releasable. It needs `gh` access
  to `BenchBox-dev/BenchBox`. `scripts/release_releasable.py newest` prints that
  commit alone, and `scripts/release_releasable.py check --sha <sha>` runs the
  commit check without the release content checks.

The `sqlglot-delivery` workflow adopts verified fork deliveries. It runs on
`develop` in `BenchBox-dev/BenchBox` after every `Trunk` run started by a push
to `develop` (whatever its conclusion), every 6 hours at :37 past 00, 06, 12
and 18 UTC, and on `workflow_dispatch` (`dry_run`, default true, and `retry`),
and is driven by `scripts/sqlglot_delivery.py`. Completions of `CI`,
`review-verdict` and `review-gate` on `chore/sqlglot-` branches only re-check
arming of an open adoption pull request; they never plan or publish.

GitHub starts scheduled runs late and drops many of them: between 2026-11-09
and 2026-11-16 the fork controller (cron 05:41 UTC) started between 12:30Z and
13:59Z and this workflow (then cron 06:37 UTC) started between 13:46Z and
16:48Z, 7 to 10 hours late. From 2026-11-28 to 2026-12-05 GitHub started 10 of
28 scheduled delivery runs. The three longest gaps were 28.7, 24.4 and 24.0
hours. In the same week, `Trunk` ran 63 times on `develop` pushes, about nine
times a day.

After the fork publishes, the next completed `Trunk` push run can start
adoption without waiting for cron. When `develop` is quiet, cron remains a
fallback, not a guaranteed six-hour bound. A run with nothing new ends at
state `current` in about a minute.

- **Trust root.** `.github/sqlglot-delivery.json` fixes the producer
  repository, workflow path, branch `main`, allowed events, artifact prefix and
  record schema and kind. A delivery record can never change it; every field
  the record repeats must equal what the trusted producer run says.
- **Plan.** `plan` lists every producer run and every
  `benchbox-sqlglot-delivery-a<attempt>` artifact (it refuses a listing whose
  count differs from `total_count`), keeps only trusted runs, reads the jobs of
  each attempt that has such an artifact and of every run newer than the newest
  one that does, and collects the successful receipt jobs
  (`delivered benchbox-sqlglot <version> sha256:<digest>`). It picks the newest
  receipt above the pin, finds the newest run and attempt that still has an
  unexpired `benchbox-sqlglot-delivery-a<attempt>` artifact, and verifies the
  record, `SHA256SUMS` and wheel bytes against the receipt. A run that only
  changes the producer's tooling, with the same version and hash, is not a new
  adoption. A delivery that fails verification fails the run; it is never
  skipped for an older one. A receipt older than the newest delivery artifact
  whose own artifact record is gone is not seen. When GitHub answers with a
  rate limit, `plan` ends with state `deferred`, proposes nothing and leaves the
  check to the next run.
- **Prepare** has no credentials. It runs the adopter
  (`scripts/adopt_sqlglot_wheel.py`) with the version, fork SHA, upstream SHA
  and hash from the verified record, requires that only the pin, the wheel
  archive, the license notice, the baseline identity and (below) the recorded
  golden corpus changed, and emits a git bundle and a pull request title and
  body. The body carries a marker that
  binds version, fork SHA, upstream SHA, hash, the producer run and attempt,
  and the adoption commit and its parent.
- **Golden corpus.** After the adopter switches the runtime, prepare runs
  `python -m tests.unit.sql_compat.golden_corpus` (every area) from the
  checkout in a fresh interpreter, so it imports the newly pinned wheel from
  `benchbox/_vendor`; it first checks that interpreter resolves the delivered
  archive. Changed files under
  `tests/unit/sql_compat/golden_corpus/recorded/*.json` go into the same single
  adoption commit, which keeps the one-commit ownership rule. The pull request
  body gains a "Golden corpus changes" section listing each changed case (area,
  case id, and the before and after output of each field that differs); past 20
  cases it gives counts per area and the first 20. A delivery that changes no
  recorded output adds nothing. Publish and arm accept only the pin, archive,
  notice, baseline, fragment and `recorded/*.json` paths. A corpus change does
  not hold the pull request by itself: it takes the normal path (CI including
  the SQL execution evidence gate, review gate, arm). To stop a release over a
  corpus change, apply `no-auto-merge` to the pull request.
- **Translated query report.** After the commit exists, prepare lists every
  changed translated query between its parent and itself:
  `scripts/sql_execution_gate/translation_report.py` checks out both trees
  and emits, per platform adapter, every benchmark query through the adapter's
  own `_get_dialect_queries` path (so base dialect, platform rewrites and
  adapter stages apply, with the benchmarks seeded so output is
  deterministic), then diffs the two emissions. No engine or cloud service
  runs. Platforms whose adapters share a dialect and query path are one entry
  named by all of them. The pull request body gains a "Translated query
  changes" section (counts per platform, the full index up to a size bound,
  and a word-level diff of the first 20 entries); a delivery that changes no
  translation says so. The full list is also written to
  `translation-changes.json` beside the prepared bundle in the workflow
  artifact. Verify, a read-only job with no credentials, recomputes the report
  from the base and the adoption commit and refuses a body whose section is
  absent, duplicated or different. Publish never runs the candidate: it checks
  that the artifact matches the digest Verify bound, regenerates the body from
  the prepared data and refuses any difference. The report is produced by the
  candidate wheel itself, so it is trusted only as far as that wheel is: the
  producer's provenance checks and the fork's protected review are what make a
  wheel trustworthy, and Verify does not defend against a hostile wheel.
  The report acknowledges nothing; the one decision taken from it is the
  execution evidence hold below. A run of the report on a four-core
  machine takes about 75 to 120 seconds for both trees. To read any adoption
  by hand: `uv run -- python -m scripts.sql_execution_gate.translation_report
  --before <old-ref> --after <new-ref>` (add `--before-vendor-from <ref>` to
  swap in another ref's wheel and pin).
- **Publish** runs only when `SQLGLOT_DELIVERY_ENABLED` is `true`, the run is
  not a dry run and the plan says `adopt`. It re-checks the bundle, pushes
  `chore/sqlglot-<version>` and opens the pull request, resuming after an
  interrupted push or pull request creation. At most one automation adoption
  pull request is open. Opening the same version and hash again changes
  nothing. A newer delivery closes an older automation pull request that is
  unarmed, unheld and not green; it waits behind one that is armed, green or
  held. A pull request counts as automation-owned only when the live head is
  the single commit whose SHA and parent the marker recorded, the body has no
  edit by anyone but the delivery App (read from the GraphQL
  `userContentEdits` history; an unreadable history refuses), and the author,
  head repository, branch name and title match. A commit email proves nothing.
  A branch left behind by an interrupted push is resumed only when its tip is
  the prepared commit, which is reproducible for an unmoved `develop`;
  otherwise it is refused and a person deletes it. Human-authored and
  human-modified pull requests and branches, and any
  pull request with the `no-auto-merge` hold, are never touched. A pair whose
  pull request was closed unmerged is not proposed again unless a person
  dispatches the workflow with `retry`, which uses a fresh
  `chore/sqlglot-<version>-retryN` branch. A pair whose adoption merged and was
  reverted is never proposed again.
- **Execution evidence hold.** A changed, added or removed translation that CI
  does not execute on the adoption pull request keeps that pull request from
  arming. A translation counts as executed only when the SQL execution evidence
  gate runs both its benchmark (`DEFAULT_BENCHMARKS` in
  `scripts/sql_execution_gate/gate.py`: TPC-H, TPC-DS and TPC-Havoc) and its
  platform (`ENGINE_CLASSES` in `scripts/sql_execution_gate/engines.py`:
  DataFusion, DuckDB, PostgreSQL and SQLite). The gate fails when any engine
  it was asked to run is unavailable (all of them by default; a local run
  without PostgreSQL names the others with `--engines`). A query that
  `expected_differences.json` records as failing on an engine does not count as
  executed on it. The nightly TPC-DS OBT gate and the live jobs in
  `docker-integration.yml` do not count, because an adoption does not trigger
  them before merge. Platforms that share one translation path count as
  executed when any of them is. The pull request body lists the queries under
  "Execution evidence required"; when the list is too long for the body, no
  pull request is opened and the version is adopted by hand. The body's marker
  records how many changed translations are unexecuted. Unless it records zero,
  arm applies `no-auto-merge`, and disables auto-merge if it is already armed;
  this includes an adoption opened without that record.
  The owner clears the hold: post the evidence as a pull request comment (do
  not edit the body, which disowns the pull request), saying whether it is a
  dry run, which shows only that the SQL is accepted, or a live result with
  checked rows; then remove the label and run `make pr-arm PR=<number>`. The
  automation never re-arms it or re-applies the label. While it is open and
  held, a newer delivery waits behind it and reconcile does not close it, so
  close a held pull request that will not be adopted.
- **Arm** runs after publish in the same job and arms an automation pull
  request only by running `scripts/trunk_revert.py arm-gate` and
  `scripts/pr_arm.py` on the exact head, as `make pr-arm` does. It re-reads
  the pull request and repeats the full ownership check live, both when it
  lists the pull request and again immediately before it runs `pr_arm.py`, and
  refuses on any mismatch. It never
  re-arms after a person disabled auto-merge or applied the hold. The one
  automation disarm it recovers from is the trunk-red disarm by
  `github-actions[bot]` (`trunk-red-disarm.yml`). The pull request is usually
  not green on the run that opens it, so a later scheduled run arms it.
- **Kill switch and dry run.** Every mutating command refuses unless the
  repository variable `SQLGLOT_DELIVERY_ENABLED` is exactly `true`. A manual
  dispatch defaults to `dry_run`: the prepare job verifies the delivery and
  writes the plan to the run summary with a read-only token, and nothing is
  published. `publish` and `arm` also take `--dry-run` for a local report of
  the actions they would take.
- **Credentials.** The publish job mints a token from the delivery GitHub App
  with `contents` and `pull-requests` write, using the secrets
  `SQLGLOT_DELIVERY_CLIENT_ID` and `SQLGLOT_DELIVERY_APP_PRIVATE_KEY`. The
  readiness job also uses the numeric `SQLGLOT_DELIVERY_APP_ID`. Without all
  three it fails with a message before any delivery token is minted, and nothing
  is published. The arming recheck does not wait for that job, so it runs the
  same check as its first step. The prepare job
  holds no secret and a read-only token, and the publish job never runs code
  from the prepared artifact.
- **Rollback.** Revert the adoption pull request on `develop`, and in the same
  reviewed pull request add `{"version", "sha256", "reason"}` to `suppressed`
  in `.github/sqlglot-delivery.json` (`forkSha` is optional and informational).
  A suppressed pair is decided from the producer's receipt alone: it is skipped
  before any artifact is downloaded, so it stays skipped after its artifact
  expires or its record stops verifying, and the next best delivery is
  considered. The skipped pairs are listed in `skippedSuppressed`.
  Reconcile closes an App proposal for that exact pair even if checks passed
  or auto-merge is armed. A maintainer hold still prevents closure.
- **Producer exceptions.** A version delivered with two hashes, or a pinned
  version delivered with a different hash, fails the run with `Producer
  exception` and names the fork. The producer owns the fix in
  `BenchBox-dev/benchbox-sqlglot`; core opens no issue and adopts nothing
  until the producer publishes a newer version.

**When to adopt by hand.** The App's pull request cannot carry edits to tests or
to baseline outcomes. Let it try first: a release that only adds rewrites, or
changes nothing BenchBox translates, needs no such edit. Adopt by hand when the
release changes SQL that a hand-written test pins, or changes an outcome in
`scripts/sqlglot_runtime_baseline.json`; the failing tests on the App's pull
request name them. Put the adoption and the expectation updates in one pull
request, explain each changed expectation, and never edit an expectation only to
make the check pass. A hand adoption does not count as an unattended delivery.

To run it, or to adopt while the workflow is disabled, use
`make sqlglot-adopt-wheel WHEEL=<path> SHA256=<digest> EXPECTED_VERSION=<version>
FORK_SHA=<sha> UPSTREAM_SHA=<sha>` (the digest may instead sit in
`<wheel>.sha256` beside it; add `DRY_RUN=1` to only verify). Take the version,
fork and upstream SHAs and wheel digest from the fork's verified delivery
record; all three identities are required, and a wheel whose identity differs
is refused before anything is changed or a dry run reports success. The wheel must be
the verified, clean, pure-Python release artifact and strictly newer than the
pinned runtime. The command installs it, rewrites `benchbox/_vendor/sqlglot.json`
and the identity in `scripts/sqlglot_runtime_baseline.json`, runs the runtime pin
and retirement/baseline checks, and restores the previous files if either fails.
It publishes nothing; review any changed baseline outcome, then open the pull
request. Give it a `chore(deps)` title with a `changed` changelog fragment, as
the delivery workflow does.
The retirement check executes a QuestDB case, so `BENCHBOX_QUESTDB_DSN` must
point at a running QuestDB. On a machine without one, add `SKIP_LOCAL_QUESTDB=1`
to the command: the QuestDB case (`questdb-dialect`) is skipped with a printed
note that it was not run locally, every other case and check still runs, and the
adoption pull request's CI runs the QuestDB case against a real QuestDB. Without
the DSN or the opt-out the command fails and names both variables. The opt-out is
refused when `GITHUB_ACTIONS` or `CI` is `true`, so CI cannot skip the case.

Both targets need the full development tree, because the lock-revision check
lives under `_project/`.
The check uses a locked environment and leaves `uv.lock` unchanged. Its revision
baseline defaults to the newest final release tag older than `VERSION`; that
tag is resolved once to a commit. CI selects changes to managed release markers,
the current version's changelog section, the lock schema, or release enforcement
inputs. Its always-required `ci-paths` job runs the check with the immutable
first parent of the tested merge commit as `BASE_REF`; a failed check blocks
`core`. Unchanged release identity avoids the dependency installation and check.
Missing baseline history fails the check. Preparation uses a frozen environment
until its explicit `uv lock` step. It validates the date and every changelog
fragment (a dry-run compile) before changing version markers; a later command
failure can leave partial changes for inspection.

After a release publishes, verify the changelog against PyPI's live publication
state rather than assuming the newest git tag was published:

```bash
uv run -- python scripts/generate_changelog_entry.py --check-release-accounting
```

If an existing GitHub Release has missing or generic notes, replace only its
body from the validated changelog section. This command is idempotent and
refuses empty notes and sections that fail the curation checks:

```bash
uv run -- python scripts/generate_changelog_entry.py \
  --version X.Y.Z --sync-github-release-notes
```

The notes-only recovery does not retag, republish to PyPI, or replace release
assets.

The fork owns the upstream lifecycle. Its `benchbox-upstream.yml` workflow
discovers a newer final upstream tag, refreshes the fork with
`python -m downstream.refresh auto`, opens the refresh pull request and merges it
once the fork's required checks pass; its `benchbox-delivery.yml` workflow then
publishes the verified wheel delivery that `sqlglot-delivery.yml` adopts here.
Refresh conflicts, failed refreshes and failing fork checks are issues in
`BenchBox-dev/benchbox-sqlglot`, not in this repository. The fork runbook,
`downstream/MAINTAINING.md`, describes its kill switch, dry runs, credentials
and recovery. This repository holds no fork-write credential and runs no refresh
of its own.

## Recovering from common failures

- **A `release-v2.yml` gate fails before publication** (`admit`, the install
  matrix, the UAT evidence check, the canary check, the fallback release UAT, or
  the release-blocking issue check): fix the cause on
  `develop` and, when the failure was in the tagged tree, tag a new version.
  Re-running a failed tag is allowed only for a run that failed before
  publishing and only while the trunk artifact for that commit is unchanged;
  see [release-artifacts.md](release-artifacts.md).
- **The trunk run of the commit is red or its dist artifact is missing or
  expired**: the commit cannot be released. Run
  `uv run -- python scripts/release_releasable.py newest` for the newest
  releasable `develop` commit, or merge a new commit and tag that one.
- **Release canary is missing, stale, or red**: inspect the latest
  `release-canary.yml` run. If the non-fast canary failed, fix through
  `develop`; if ruleset drift failed, update the live GitHub ruleset or
  `docs/internal/repo-admin-settings.md` so they match.
- **Wheel content is wrong**: adjust `pyproject.toml` / `MANIFEST.in`
  excludes on `develop`, then release a patch version. PyPI rejects
  re-uploads of an existing version, so always bump.
- **`release-v2.yml` fails after publication**: investigate via `gh run view`,
  fix the underlying issue, bump to the next patch version, and release again.
  Do **not** force-push or re-tag; the tag is already public.

## Recovering from a broken PyPI release

PyPI versions are **immutable**: once `X.Y.Z` is published you cannot
re-upload or delete-and-replace it, even to fix a broken build. This is
generalized guidance — `_project/TODO/main/active/release-recovery-v0-3-1.yaml`
is the worked precedent for what happens when this bites in
practice: `v0.3.0` published 2026-05-16 with a broken clean import
(`ModuleNotFoundError: No module named 'pandas'`) and sat as PyPI-latest,
uncaught, for over a month, because nightly's package-install test built a
wheel from `develop` rather than checking the artifact actually on PyPI.
(`.github/workflows/release-canary.yml`'s `pypi-latest-installability` job
now closes that specific detection gap going forward — see "Release canary
and ruleset drift" above.)

Two response options once a bad version is confirmed on PyPI, and when to
use each:

- **Yank the broken version.** PyPI's "yank" (`pip index` / PyPI project UI)
  hides a release from default dependency resolution without deleting it —
  existing installs that already pinned the bad version are unaffected, but
  new `pip install benchbox` resolutions skip it and fall back to the latest
  non-yanked version. Use this when there is a safe prior version to fall
  back to and the fix is not ready yet.
- **Ship a `.postN` or the next patch.** This repo's actual precedent is a
  full next patch release (`v0.3.0` -> `v0.3.1`), not a `.postN` suffix, per
  `release-recovery-v0-3-1`. Use this when the fix is ready quickly and a
  monotonic forward release is cleaner than yanking (e.g. there is no good
  prior fallback version, or you want users who already resolved the bad
  version to get the fix on their next install/upgrade rather than silently
  falling back).

Either path is a judgment call based on the incident (is there a safe
fallback version, is a fix already close) — it is not automated by the
canary itself; a canary failure is a signal to make that call, not a
trigger for an automatic rollback action.

The forward-fix path uses the same flow as any other release — there is no
separate recovery procedure. Follow "The flow" with the next patch version.

## Reference

- Make targets: `release-prep`, `release-check`.
- Publisher: `.github/workflows/release-v2.yml`; contract in
  [release-artifacts.md](release-artifacts.md).
- Canary workflow: `.github/workflows/release-canary.yml`.
- Ruleset drift gate: `scripts/ruleset_drift_check.py`.
- Release preparation and pre-tag check: `scripts/release_flow.py`.
- Version updater: `scripts/update_version.py`.
- Changelog generator: `scripts/generate_changelog_entry.py`.
