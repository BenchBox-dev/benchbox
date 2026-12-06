# SQLGlot downstream maintenance decision and delivery evidence

This record closes `sql-transpiler-maintenance-decision`. It links the decision
documents and reviews and records what was delivered. Except for the 2026-11-05
supersession, the 2026-12-01 decisions and the 2026-12-04 decision below, it
makes no new decision.

## Supersession, 2026-11-05: delivery boundary

The owner moved fork refresh and wheel delivery to the fork. This section
supersedes the refresh ownership and manual adoption statements under "Refresh
and rollback ownership" and the source-review-at-core convention recorded for
fork-diff governance (tracker item `sqlglot-fork-review-h1-governance`).

Fork `BenchBox-dev/benchbox-sqlglot` owns:

- upstream discovery, deterministic refresh, the fork pull request and its
  protected merge (`.github/workflows/benchbox-upstream.yml`,
  `downstream/controller.py`; off unless `BENCHBOX_UPSTREAM_ENABLED` is set);
- source, runtime, engine and distribution verification;
- verified wheel delivery (`.github/workflows/benchbox-delivery.yml`): one
  version maps to one wheel hash, the receipt job reports
  `delivered benchbox-sqlglot <version> sha256:<hash>`, and the artifact
  `benchbox-sqlglot-delivery-a<attempt>` holds `delivery.json` (schema 1). An
  expired artifact is recovered by rerunning the canonical distribution
  workflow at the same source SHA.
- the fork writer App, which exists only in the fork. Upstream, build and
  producer exceptions are fork issues; the runbook is `downstream/MAINTAINING.md`
  in the fork.

BenchBox core only consumes the delivery:

- `.github/workflows/sqlglot-delivery.yml` and `scripts/sqlglot_delivery.py`
  verify the trusted producer origin fixed in `.github/sqlglot-delivery.json`
  and run `scripts/adopt_sqlglot_wheel.py` with the required expected version,
  fork SHA, upstream SHA and wheel hash.
- The workflow opens one App-authored adoption PR at a time and arms it only
  through the existing `scripts/pr_arm.py` rules: never after a human hold or
  disarm; only `trunk-red-disarm` disarms may be re-armed.
- A reverted pair goes in the reviewed `suppressed` list.
- `SQLGLOT_DELIVERY_ENABLED` is the kill switch; the default is dry run.
- Wrapper, install and adoption exceptions are core issues. The core App has
  contents and pull-requests write only, and core holds no fork-write
  credential.
- Core no longer reviews fork source at adoption. The oracle reviews the actual
  core PR as for any PR; Theseus is unchanged. Fork-side diagnostics are native
  `git diff` in the fork and the delivery record.
- Manual fallback: `make sqlglot-adopt-wheel WHEEL=<path> SHA256=<digest>
  EXPECTED_VERSION=<version> FORK_SHA=<sha> UPSTREAM_SHA=<sha>`.

Activated 2026-11-07. Upstream v30.30.0 went through the automated path: the
fork controller opened and merged the refresh (fork PR #85), the fork delivered
30.30.0.1, and the core App opened, armed and merged the adoption (#3997). The
legacy core producer was then removed: `.github/workflows/sqlglot-fork-refresh.yml`,
`scripts/sqlglot_fork_refresh.py`, `make sqlglot-fork-diff`
(`scripts/sqlglot_fork_diff.py`), their tests and the PR-template fork-diff
checkbox; its `SQLGLOT_FORK_REFRESH_TOKEN` secret is deleted with it.
`scripts/check_sqlglot_upstream_freshness.py` and
`scripts/check_sqlglot_advisories.py` stay release policy, not adoption
orchestration.

## Decisions, 2026-12-01: refresh model of the fork

The owner chose these in decision dialogs on 2026-12-01. The follow-ups dated
2026-12-02 are marked. The decisions replace three earlier ones:

- the 2026-11-14 decision to probe upstream `main` daily;
- the 2026-11-17 decision to keep staged conflict resolutions;
- the 2026-11-17 definition of a certified ("hands-off") release.

None of the three is recorded in this record or elsewhere in `_project/`. The
first two are described only by their removal in fork PR #196 (probe of `main`,
staged resolutions). No text of the third was found, so what it said is not
documented here. The new definition is below.

Citations are fork PRs in `BenchBox-dev/benchbox-sqlglot` unless marked BenchBox.
Each was read from GitHub on 2026-12-02 and read again on 2026-12-05, when the
later events below were added.

### Refresh only on upstream tags

The fork no longer probes upstream `main`. The controller's daily schedule checks
for a new upstream tag only. Fork PR #196, merged.

Reason (from that PR): probing `main` opened 68 assigned drift issues in 16 days,
and 17 of the last 24 needed no change.

### No staged resolutions

Conflicts are resolved by hand on a `refresh/hand-<tag>` branch when a tag
arrives. A carried patch applies or the refresh stops. Fork PR #196, merged.

Reason (from that PR): a staged resolution written against `main` can miss the
next tag. The v30.36.0 refresh stopped because a staged fix relied on an
upstream commit made after the tag.

### Hands-off release, redefined

- A conflict-free upstream tag reaches BenchBox with no one acting.
- A conflicting tag gets a hand refresh within 5 working days of its issue. The
  refresh PR records the conflict count and the hands-on minutes in a
  `## Hand refresh effort` section.

Fork PR #196, merged. Whether the controller's own refresh PR merges without a
person is not yet observed; see the open point under "Review of fork pull
requests".

### Strict patch apply

Carried patches apply with plain `git apply` (no `--3way`) in local checks and in
CI. Three-way merge is an explicit opt-in (`candidate --three-way`) for a person
resolving a conflict, and the result must replay strictly. Fork PR #199, merged.

Measured before the decision, patches failing to apply:

| Upstream tag | Carried patches | Strict apply fails | With `--3way` fails |
| --- | --- | --- | --- |
| v30.35.0 | 24 | 16 | 15 |
| v30.36.0 | 23 | 16 | 14 |

The owner accepted about 2 extra conflicting patches per tag.

### Review of fork pull requests

The fork uses Theseus review through the shared `benchbox-review` App (App id
5201041). A SHIP verdict on the exact head is required before merge.

- Wiring: fork PR #195 (Theseus pin 0.2.24), merged.
- Controller and delivery accept the App-posted `review-gate` status and fail
  closed on other merge blockers: fork PR #197, merged.
- Conflict-free controller refreshes bypass review through a separate ruleset,
  `review-gate` (id 28570526, enforcement active, default branch). It requires
  the `review-gate` status from integration 5201041. Its only bypass actor is the
  controller App `benchbox-sqlglot-upstream` (integration 5650791, bypass mode
  `pull_request`).
- The ruleset `main-protection` (id 25820829: 20 required CI checks, no bypass
  actors) is unchanged, so refresh PRs still need all CI checks.
- The fork's 8 review secrets were copied from BenchBox's keychain Theseus store
  (service `theseus.infra`, accounts `BenchBox-dev/BenchBox:review:<NAME>`) into
  fork-scoped names. `theseus infra setup` delivered them to the fork's `review`
  environment, whose deployment branch policy allows `main` only.
- Until the hosted gate was live, a SHIP from `theseus local-review` on the exact
  head, recorded in the PR body, was required. It was used for fork PRs #196 to
  #200.
- 2026-12-02: the fork was added to the benchbox-review installation (its
  repository selection is now "all") and the hosted gate went live. The first
  App-posted review was on fork PR #200 (2026-12-02 13:43 UTC), which then took
  the App's `review-verdict` and `review-gate` successes. The sweep schedules
  passed on their first scheduled runs: `review-verdict` run 47005440724 and
  `review-gate` run 47007890594 (2026-12-03, on `d7944e4e`).
- Not yet observed: how GitHub treats a controller refresh PR merged through the
  bypass. It is checked at the first real conflict-free refresh. v30.37.0
  conflicted, so it is still an open point on the certification item.
- Attester actions are owner-only. Agents never post `Stand-in review: APPROVE`,
  `Review adjudication:` or `Review backoff reset:` comments and never run
  `local-review --adjudicate`.

### SQLite time-dropping interval arithmetic

`ts + INTERVAL` on an untyped TIMESTAMP column, written as `DATE()` for SQLite,
returns wrong rows. BenchBox fails loudly instead of guessing the column type:
BenchBox PR #4600 (merged), `SqliteTimeDroppingIntervalError`. The fork pins the
warning text and the typed case in fork PR #198 (merged). Updating the fork's
ENGINE-GAPS entry is fork PR #201 (merged 2026-12-02).

### SQLite patch consolidation

A measured spike moved the 11 SQLite carried patches behind a one-line hook and a
fork-owned subclass module.

- Output was identical at v30.36.0: 39,626 transpilations, 0 differences.
- No fork text sat near any of 46 upstream hunks across the four refreshes
  v30.30.0 to v30.36.0. The SQLite family was 10 to 13 of the 15 to 16 patches
  failing strict replay at each tag.
- The risk is silent drift: 0, 2, 3 and 8 upstream hunks per transition fell in
  methods the module overrides.

2026-12-02 owner decision: adopt, with a drift report on every refresh. The
report lists upstream hunks in overridden methods, and a non-empty report means
the refresh is not conflict-free. Rejected: adopting without the drift report,
keeping the patches, and waiting for more tags.

Implemented in fork PR #202 (merged 2026-12-02, merge `d7944e4e`, version
30.36.0.3):

- Nine of the SQLite patches became one fork-owned file,
  `sqlglot/generators/sqlite_benchbox.py`, with a one-line carried patch
  (`sqlite-generator-hook`) that imports it from upstream's `sqlite.py`. Two
  other SQLite-related entries keep only their non-SQLite files.
- `downstream/drift.py` produces the drift report. The controller routes a
  non-empty report as outcome `drift`, handled like a conflict: an issue, no
  pull request, and a hand refresh within 5 working days, so nothing merges
  through the review bypass. Replayed on v30.35.0 to v30.36.0 it lists 11 hunks
  (the spike's heuristic had counted 8).
- The differential run on the final head found 0 generated-SQL differences
  against the previous `main`, in both the pure Python and the compiled build.

#### Placement for the compiled build

The module lives in `sqlglot/generators/`, not in `sqlglot/benchbox/` where the
spike had put it. The compiled build (`sqlglotc`) compiles every file in
`sqlglot/generators/`, and an interpreted class cannot subclass a compiled
upstream one: with the module in `sqlglot/benchbox/` the compiled build fails
at import with `interpreted classes cannot inherit from compiled`. The owner
approved the placement in the pull request.

Rejected: adding `sqlglot/benchbox/` to `sqlglotc`'s compile list, which would
be a new carried patch on an upstream build file.

### First conflicting tag under the model

Upstream v30.37.0 was the first tag to stop at a conflict under the tag-only
model. The controller's run 47043810978 stopped on the carried patch
`doris-starrocks-named-windows` and opened fork issue #203 on 2026-12-03. Fork PR
#204 (merged 2026-12-04, merge `b7512f27`, version 30.37.0.1) was the hand
refresh, about 22 hours after the issue and well inside the 5 working days. It
closes #203 and records 1 conflict and 10 hands-on minutes. The drift report was
empty. The same PR retired the carried patch `doris-array-size`, with the
owner's approval on 2026-12-03, because upstream v30.37.0 now sets
`ARRAY_SIZE_NAME` on its Doris generator.

### No semantic test gate on refreshes

The proposed semantic test gate for refreshes is dropped. It would run unreleased
upstream code in a job that holds a write token.

### Current adoption

BenchBox adopted benchbox-sqlglot 30.36.0.2 in BenchBox PR #4599 (merged). The
failure of the earlier adoption attempt, PR #4573 (closed), was a timing race in
a test, fixed in BenchBox PR #4602 (merged).

The adoption of 30.36.0.3 (BenchBox PR #4628) was closed on 2026-12-04,
superseded by PR #4653. On 2026-12-03 the owner chose to adopt 30.37.0.x instead
of adding a freshness waiver, and BenchBox PR #4653 adopted benchbox-sqlglot
30.37.0.1 (merged 2026-12-04, merge `6be0d302`; fork commit `b7512f27`,
upstream v30.37.0 commit `a7124cf8`).

## Decision, 2026-12-04: grace period for the upstream freshness gate

The owner chose this in a decision dialog on 2026-12-04. It supersedes the rule
under "Refresh and rollback ownership" that "a newer upstream tag fails until
the fork is refreshed or an owner-reviewed, expiring waiver is added".

`scripts/check_sqlglot_upstream_freshness.py` now allows a grace period:

- The window is 72 hours (`GRACE_PERIOD`, next to `MAX_WAIVER_DAYS`).
- It starts at the commit date of the oldest final upstream tag newer than the
  runtime's base. Upstream uses lightweight tags and publishes no GitHub
  releases, so the commit date is the only date available. A later upstream
  tag does not restart the window; adopting any newer tag moves the base.
- The check reads the date with a shallow `git fetch` of that one tag, not the
  GitHub REST API, so CI needs no token and meets no rate limit. If the date
  cannot be read, the check fails, as it does when upstream is unreachable. A
  commit date in the future counts as the time of the check.
- Within the window the check passes with a warning naming the base tag, the
  oldest newer tag, its commit date and when the window ends (UTC); in GitHub
  Actions the warning is a `::warning::` annotation. After the window the
  failure message also says when the window ended.
- The rule is the same everywhere the check runs, including the release in
  `release-v2.yml`. Waivers are unchanged and are still needed beyond the
  window; a valid waiver for the newest tag passes regardless of the window.
- The advisory gate (`scripts/check_sqlglot_advisories.py`) has no waiver and
  no grace period.

Reason: upstream tagged v30.38.0 at 14:29 UTC on 2026-12-04 and the gate failed
at once, before the automated refresh could start. The unattended path from an
upstream tag to BenchBox `develop` takes 1 to 3 days:

| Step | Measured |
| --- | --- |
| Fork tag check (cron `41 5 * * *`) | GitHub started it 9 to 19 hours late |
| Fork CI and delivery | about 1 hour |
| BenchBox `sqlglot-delivery.yml` (cron `37 0,6,12,18 * * *`) | GitHub skipped it for about 28 hours, 03:29Z on 2026-12-02 to 08:10Z on 2026-12-03 |
| Adoption pull request CI | about 2 hours |

A tag that conflicts with the fork's patches gets a hand refresh within 5
working days (see "Hands-off release, redefined"); such a tag needs a waiver
once the window ends. The window lets at least one nightly refresh cycle finish
before the gate blocks merges.

Rejected:

- Counting until the fork controller has run once: it depends on another
  repository, and the window has no fixed length when schedules start late or
  are skipped.
- An automatic waiver pull request per tag: review churn, and merges stay
  blocked until it lands.
- 48 hours: does not cover a skipped delivery schedule.
- 5 working days or 7 days: a broken delivery pipeline would go unnoticed too
  long.
- Anchoring to the newest tag: frequent upstream tags would let BenchBox fall
  behind indefinitely.
- Keeping releases strict: a release-preparation pull request could pass the
  check and the release itself then fail.

Starting the delivery from the fork instead of on BenchBox's schedule is out of
scope here and stays with tracker item
`sqlglot-core-delivery-waits-on-dropped-schedules-20261203`.

## Decision documents

- Distribution plan: `_project/decisions/sqlglot-soft-fork-plan.md`.
- External plan reviews and every accepted, narrowed and rebutted finding
  disposition (Muse M1-M17, Antigravity A1-A13, and the wheel-only delivery
  amendment): `_project/decisions/sqlglot-soft-fork-review.md`.
- Transpilation ownership plan: `_project/decisions/sqlglot-fork-transpilation-plan.md`.
- ADR: `docs/development/adr/adr-sqlglot-fork-owns-transpilation.md`, which
  supersedes in part `adr-sqlglot-use-and-non-use.md` and
  `adr-sql-compat-phase-aware-pipeline.md`.

## Selected maintenance boundary

The owner selected a maintained, permanent soft fork,
`BenchBox-dev/benchbox-sqlglot`, that owns SQL transpilation. The reviewed plan
replaced the earlier undecided SQLGlot-versus-Polyglot comparison as the
adoption gate.

- BenchBox ships only the pinned pure-Python runtime wheel, loaded from package
  data as `benchbox._vendor.sqlglot`. There is no PyPI fork project, Git
  dependency, unpacked source tree or runtime download.
- BenchBox calls the fork through `translate_sql_query` and the wrapper functions
  beside it (`translate_ddl`, `apply_rewrite`). Benchmark definitions, execution,
  validation, DataFrame translation, governance metadata and the
  platform-to-dialect mapping stay in BenchBox.
- A fork change reaches users only through a BenchBox release. Publishing a
  BenchBox release stays a separate owner-authorized action.

## Delivered revisions

| Item | Evidence |
| --- | --- |
| Initial wheel-only adoption (`sqlglot-soft-fork-adoption`) | BenchBox PR #3139, merge `85524edddddb5ef53788665f09fc18b9949219e2` |
| Fork tooling and private wheel build (`sqlglot-soft-fork-source`, `-distribution`, `-publish`) | Fork PRs #1 to #4 (`BenchBox-dev/benchbox-sqlglot`) |
| Ownership plan and ADR | BenchBox PRs #3180, #3198, #3203 |
| Fork-diff and soundness-path governance | BenchBox PR #3345 |
| Runtime adoption of fork 30.25.0.1 | BenchBox PR #3587, merge `432934279005ea25ed000125358b5e0937aa08fd` |
| Current runtime (fork 30.37.0.1 on upstream v30.37.0) | Fork PR #204 (`BenchBox-dev/benchbox-sqlglot`), merge `b7512f270e88e3e32390f988f6d52c25641a2ac0`; adopted in BenchBox PR #4653 |
| Freshness waivers for upstream v30.25.0, v30.26.0 and v30.27.0 (each removed by the adoption that supersedes it) | BenchBox PRs #3586, #3740, #3807 |
| Advisory visibility gate | BenchBox PR #3453, merge `818268a2b7c92f6490698d845432efe2787f4c8d` |

Current release identity, from `benchbox/_vendor/sqlglot.json`:

- fork version `30.37.0.1` (upstream `30.37.0`, fork revision 1);
- fork commit `b7512f270e88e3e32390f988f6d52c25641a2ac0` (fork PR #204);
- upstream commit `a7124cf8e695a28cdac946837111949d55ed20d2`;
- wheel `benchbox_sqlglot-30.37.0.1-py3-none-any.whl`, SHA256
  `621fc76fe0c5ccc466262b1f0aad9d271053e565443a09aa40cb398e5d9097f0`.

Earlier refreshes (upstream v30.24.0 and v30.25.0) and the adoption slices A1 to
A5 are recorded in the tracker as done, with the BenchBox PRs in the git history.

## Refresh and rollback ownership

- The BenchBox maintainer owns refreshes. The fork runbook is
  `downstream/MAINTAINING.md` in the fork: replay carried patches onto an
  explicit newer upstream tag in a disposable candidate, stop on conflicts, then
  merge upstream ancestry into a descendant integration branch.
- Freshness and advisory gates enforce the cadence:
  `scripts/check_sqlglot_upstream_freshness.py` (a newer upstream tag fails 72
  hours after the commit date of the oldest tag newer than the base, until the
  fork is refreshed or an owner-reviewed, expiring waiver is added to
  `scripts/sqlglot_refresh_waiver.json`; see the 2026-12-04 decision) and
  `scripts/check_sqlglot_advisories.py` (no waiver). Both run only through
  `make release-check`, which the `ci-paths` job in `ci.yml` and
  `release-v2.yml` call.
- Adoption runs `make sqlglot-adopt-wheel WHEEL=<path> SHA256=<digest>`, which
  updates the pin and the runtime baseline together and restores them on failure.
  See `docs/internal/release-guide.md`.
- Rollback reverts the adoption pull request, restoring the previous wheel, pin
  and baseline together. The initial rollback restored the pre-migration imports
  and public SQLGlot 30.18.0; its drill passed (plan, "Measured results"). Neither
  rollback rewrites immutable fork refs.
- An empty carried patch set triggers an owner decision on retiring the fork,
  never an automatic namespace change.

## Unfinished research

`sql-transpiler-comparison-evidence` was finished (PR #3596). The Polyglot
research items remain open and are not resumed by this record:
`polyglot-benchbox-integration-assessment` and
`polyglot-source-aware-division-spike`. Neither is claimed complete, and
neither gates the fork. Public publication of any artifact still requires explicit owner
approval of the concrete artifacts.
