# Nightly T3 validation

**Audience:** maintainers who own a failing nightly domain, and release managers
checking whether open nightly failures block a release.
**Workflow:** `.github/workflows/nightly-v2.yml` (scheduled for 21:30 UTC daily and on
`workflow_dispatch`, with an optional `domain` input to run one domain). Actual start times
vary with GitHub Actions scheduled queue latency.

Tier 3 covers checks that are too slow, too broad, or too environment-specific
for pull requests. The workflow runs each check family as its own job, so one
red domain does not hide the others, and each domain uploads its own artifacts.

## Domains and labels

| Label | Job | What it checks |
|-------|-----|----------------|
| `t3:matrix` | `matrix` | Wheel build and install smoke on Python 3.11 to 3.14 across Ubuntu and Windows, plus one bundled `dbgen` and one `dsdgen` run per runner. |
| `t3:extension` | `extension` | DuckDB `datasketches` community-extension smoke, which catches upstream rebuilds. |
| `t3:throughput` | `throughput` | DuckDB TPC-H SF1 `run-official --streams 3` cell, plus the DuckDB throughput integration tests. It fails when a requested stream is missing or fails, and evaluates the Throughput@Size floor from retained baselines of scheduled `nightly-v2.yml` runs and of the retained scheduled runs of the retired Nightly Validation workflow, which it finds through the Actions runs endpoint filtered by the retired workflow path, because the workflows endpoint no longer lists a workflow whose file was deleted. The newest 30 retired runs from the last 90 days (the artifact retention) are read, and an empty result is reported as a notice with the count. |
| `t3:throughput-cedardb` | `throughput-cedardb` | CedarDB TPC-H SF1 `run-official --streams 3` cell from the `ghcr.io/benchbox-dev/cedardb` image seeded by the `mirror-cedardb` job. It gates the nightly signal. |
| `t3:fullspec-chdb` | `fullspec-chdb` | ClickHouse Local (chDB) full-specification cells at SF1: TPC-H `run-official --streams 2` (load, power, throughput, RF1/RF2) and TPC-DS `run-official --streams 4` (load, power, throughput, data maintenance). chDB has no transactions, so the bundle records `transactional: false` on every refresh step. Each cell asserts the requested stream count and per-stream success. |
| `t3:fullspec-cedardb` | `fullspec-cedardb` | CedarDB TPC-DS SF1 `run-official --streams 4` cell (load, power, throughput, data maintenance) from the `ghcr.io/benchbox-dev/cedardb` image seeded by the `mirror-cedardb` job. A mirror failure skips the cell but still fails this domain, so its issue opens or updates alongside `t3:throughput-cedardb`. |
| `t3:drift` | `drift` | Corpus privacy scan of the develop checkout (`results-data/`), and vendor pricing drift (cross-surface baseline drift is owned by `cross-surface-baseline-autodetect.yml`). Scheduled runs execute it on Mondays (UTC); a manual run executes it unless `run_drift` is cleared. |
| `t3:quarantine` | `quarantine` | Runs tests marked `quarantine` (`pytest.ini` registers the marker). A pre-check skips Python/Java/`uv` setup in seconds when zero quarantined tests exist in `tests/`. |
| `t3:liveness` | `liveness` | Fails when a workflow with a `schedule:` trigger has no scheduled run inside its cadence window, and prints the newest ten scheduled runs of any workflow it flags. It measures cadence only: a recent scheduled run counts as alive whatever its conclusion, and a failed run is reported by its own `t3:<domain>` issue when the report job runs (see [Liveness versus success](#liveness-versus-success)). Runs `scripts/scheduled_workflow_liveness.py`. |
| `t3:windows-medium` | `windows-medium` | The medium tests of `tests/unit/utils` and `tests/unit/test_session_isolation.py` on `windows-latest` with Python 3.12: publication, file locks, table formats and process control (30-minute timeout; about 12 minutes measured). They run in one process (`-n 0`), because the runner was lost twice when the same tests ran in parallel. |
| `t3:windows` | `windows` | The fast unit tier on `windows-latest` with Python 3.12 (`BENCHBOX_MAX_XDIST_WORKERS=4`, no coverage gate, 50-minute timeout). Pull requests run only the test files their change selects on the same runner and marker through the `windows-tests` job in `ci.yml`, which the required `core` context aggregates. This domain stays the full-suite backstop for tests the selection does not reach. |
| `t3:tpcds-obt` | `tpcds-obt` | Runs `make tpcds-obt-equivalence TPCDS_OBT_EQUIVALENCE_SF=1`: every served OBT query against its TPC-DS query on DuckDB at SF1 with identical dsqgen parameters, failing on an unlisted divergence or a listed query that now matches (see `tests/integration/test_tpcds_obt_equivalence.py`). The PR tier runs the same test at SF0.01. |
| `t3:sql-execution-gate-obt` | `sql-execution-gate-obt` | Runs the SQL execution gate for the `tpcds_obt` benchmark at SF0.01 against the digest-pinned `ghcr.io/benchbox-dev/postgres` service (`make sql-execution-gate`, no baseline ref) and uploads the gate report. |
| `t3:security` | `security` | Runs `make security-audit` (`uv run --with pip-audit -- pip-audit` against the synced project environment, using the default tracked CVE ignore list in `make/quality.mk`) and uploads the audit output as `t3-security`. |
| `t3:cross-engine` | `cross-engine` | TPC-H SF=0.01 result comparison of DuckDB (reference) against DataFusion, Polars DataFrame and `chdb`/ClickHouse-local, one matrix leg per comparison, from `tests/integration/validation/test_cross_platform.py` (`live_integration` marker). A diverging query fails its leg; the leg uploads `t3-cross-engine-tpch-<comparison>` with the pytest JSON report and a structured diff (`scripts/cross_engine_diff_artifact.py`). Triage follows `docs/internal/result-validation-triage.md`. |
| `t3:integration-smoke` | `integration-smoke` | The `platform_smoke or (integration and fast)` integration subset on Ubuntu (`make test-integration-smoke`) and Windows (the same marker expression run directly with pytest), Python 3.12. |
| `t3:integration` | `integration` | The non-slow, non-live integration suite and the `requires_table_formats` presorted-generation tests, one matrix leg each, with JUnit uploaded as `t3-integration-<suite>`. |
| `t3:parity` | `parity` | Runs `make parity-check`: parity fixtures match their Python source. The pull-request lane runs the same check only when visualization paths change. |
| `t3:sqlglot-generator` | `sqlglot-generator` | Deterministic generated SQLGlot translation cases (PostgreSQL to DuckDB, 1024 cases, 300 s deadline, seeded by the run id) after validating the known-failure policy. A discovered divergence fails the domain and uploads the replay artifact `t3-sqlglot-generator`. |
| `t3:oldest-table-readers` | `oldest-table-readers` | Installs the lowest `deltalake` and `pyiceberg` that `pyproject.toml` allows (`uv pip compile --resolution lowest-direct`) and runs the table-parts, repair, conversion and codec tests against them. A failure means the code needs a newer release: raise the minimum in `pyproject.toml`. |
| `t3:mirror-tpcdi` | `mirror-tpcdi` | Seeds the digest-pinned `ghcr.io/benchbox-dev` mirrors of the TPC-DI server images that the `tpcdi-engine` jobs in `ci.yml` and the TPC-DI SF3 evidence jobs pull. |
| `t3:mirror-questdb` | `mirror-questdb` | Seeds the digest-pinned `ghcr.io/benchbox-dev/questdb` mirror that the pull-request QuestDB service in `ci.yml` pulls. |
| `t3:mirror-postgres17` | `mirror-postgres17` | Seeds the digest-pinned `ghcr.io/benchbox-dev/postgres` PostgreSQL 17 mirror that the pull-request SQL execution evidence job in `ci.yml` and the `t3:sql-execution-gate-obt` domain pull. |

Retired domains (2026-12-09): `t3:perf` (shared-VM noise exceeded floors; `t3:throughput` tracks DuckDB SF1), `t3:durations` (unconsumed artifact; `fast-duration-baseline-refresh.yml` and `release-canary.yml` cover fast/medium/slow), `t3:docker` (consolidated into `docker-integration.yml` with `postgres17` and schedule issue reporting), `t3:ruleset-drift` and `t3:install` (solely owned by `release-canary.yml`), and `t3:cloud` (always skipped).

## Legacy workflow retirement

The Nightly Validation workflow (daily at 06:00 UTC) and the Cross-Platform
Validation workflow (daily at 03:00 UTC) were retired in favour of this workflow
and one small standalone workflow, `green-unmerged-sweep.yml`. Every job was
mapped to one disposition on 2026-10-27; the owner chose the dispositions for the
first four rows, and the rest follow the rule that a job with no equal elsewhere
is ported rather than dropped. Both legacy files were removed once this workflow
had two or three green `workflow_dispatch` runs and one green scheduled run.
Scheduled-run history under the old workflow paths stays in GitHub and the
throughput floor lookup still reads it (the `t3:throughput` domain). Timeouts are the declared
`timeout-minutes`; "default" means none was declared (GitHub's 360-minute
limit). Measured runtimes were not recorded in the legacy files.

| Legacy job | Trigger | What it checked | Failure semantics | Timeout | Disposition |
|------------|---------|-----------------|-------------------|---------|-------------|
| Nightly Validation `security` | schedule, dispatch | `pip-audit` over the synced dev environment | Red job | default | **Port** to `t3:security`. |
| Cross-Platform Validation `cross-platform-validation` | schedule, dispatch (`query_subset` input) | DuckDB against DataFusion, Polars DataFrame and ClickHouse-local on TPC-H SF=0.01 | Red leg with a diff artifact | default | **Port** to `t3:cross-engine`. The `query_subset` dispatch input is not carried; narrow a run locally with `pytest -k`. |
| Nightly Validation `integration-smoke` | schedule, dispatch | Smoke integration subset on Ubuntu and Windows | Red leg | default | **Port** to `t3:integration-smoke`. |
| Nightly Validation `green-unmerged-sweep` | schedule, dispatch | `_project/scripts/green_unmerged_sweep.py --apply`, which upserts the "Green-but-unmerged PR sweep" issue (#1508) | Red job | 10 | **Keep** as `.github/workflows/green-unmerged-sweep.yml` (daily 06:11 UTC, dispatch). It is repository hygiene rather than a nightly validation domain, so it stays out of the `t3:*` report. The script upserts one issue (#1508). |
| Nightly Validation `slow-tier-observation` | schedule, dispatch | Slow-tier tests plus a duration-file refresh, `continue-on-error` | Never red | 90 | **Drop** (owner decision 2026-10-27). It was observation-only and could not fail the run; slow-tier correctness is gated by the PR, trunk and release-canary lanes (`t3:durations` was later retired on 2026-12-09). |
| Nightly Validation `duckdb-preview` | schedule, dispatch | DuckDB 2.0 preview (`1.6.0.dev379`) compatibility suite | Red job | 20 | **Drop** (owner decision 2026-10-27). Compatibility with an unreleased DuckDB preview is not a supported-platform commitment. Re-add it when DuckDB 2.0 is a release target. |
| Nightly Validation `pyspark-tests` | schedule, dispatch | `make test-pyspark`, `continue-on-error` | Never red | default | **Drop** (owner decision 2026-10-27). It could not fail the run, and PySpark is not a supported nightly platform. |
| Nightly Validation `test` | schedule, dispatch | Lint, type check and fast tier with coverage on Ubuntu 3.11 to 3.14, macOS 3.12, Windows 3.11 and 3.12 (Windows `continue-on-error`) | Red leg | 90 | **Drop**. The fast tier runs on every pull request and trunk commit (`ci.yml`, `trunk.yml`, including a Python 3.14 leg and macOS and Windows legs), `t3:windows` is the daily Windows backstop, `t3:matrix` covers every interpreter on every OS, and `trunk-coverage.yml` owns coverage. |
| Nightly Validation `binary-framing` | schedule, dispatch | Bundled `dbgen` framing guard on three OSes | Red leg | default | **Drop**, already ported: `t3:matrix` runs the same test on every Python 3.12 runner. Pull request CI no longer runs it (owner decision 2026-12-15). |
| Nightly Validation `test-package` | schedule, dispatch | Wheel build and install smoke on Ubuntu and Windows | Red leg | default | **Drop**, already ported: `t3:matrix` builds and installs the wheel on three OSes and four interpreters. |
| Nightly Validation `check-test-patterns` | schedule, dispatch | `scripts/check_patch_safety.py` | Red job | default | **Drop**: `ci.yml` runs the same script on every pull request. |
| Nightly Validation `scheduled-workflow-liveness` | schedule, dispatch | Every scheduled workflow has a recent scheduled run | Red job | 10 | **Drop**, already ported as `t3:liveness`. |
| Nightly Validation `ruleset-drift` | schedule, dispatch | Live rulesets against the runbook | `continue-on-error` | 5 | **Drop** (originally ported as `t3:ruleset-drift`, later retired from `nightly-v2.yml` on 2026-12-09; `release-canary.yml` is the sole scheduled owner). |
| Nightly Validation `postgres-integration` | schedule, dispatch | PostgreSQL live suite against the digest-pinned PostgreSQL 17 mirror | Red job; refuses a run with no passing tests | 15 | **Drop** (originally ported to `t3:docker`, later consolidated into `docker-integration.yml`'s `postgres17` job on 2026-12-09). |
| Nightly Validation `mirror-postgres17` | schedule, dispatch | Seeds the PostgreSQL 17 GHCR mirror | Red job | n/a | **Port** to `t3:mirror-postgres17`: `ci.yml` and `t3:sql-execution-gate-obt` pull the mirrored digest and nothing else seeds it. |
| Nightly Validation `cloud-live-plan-capture` | schedule, dispatch | Credentialed plan-capture tests for Snowflake, BigQuery, Redshift and MotherDuck | Red job | 15 | **Drop** (originally ported as opt-in `t3:cloud`, later retired on 2026-12-09). |
| Nightly Validation `mirror-questdb` | schedule, dispatch | Seeds the QuestDB GHCR mirror | Red job | n/a | **Port** to `t3:mirror-questdb`: `ci.yml` pulls the mirrored digest and nothing else seeds it. |
| Nightly Validation `sqlglot-generator` | schedule, dispatch | Generated SQLGlot translation pilot | Red job; replay artifact | 10 | **Port** to `t3:sqlglot-generator`: seeded discovery has no pull-request equivalent. |
| Nightly Validation `integration` and `integration-table-formats` | schedule, dispatch | Non-slow integration suite and table-format tests | Red job | 20 each | **Port** to `t3:integration`: no other lane runs these selections. |
| Nightly Validation `parity` | schedule, dispatch | `make parity-check` | Red job | default | **Port** to `t3:parity`: the pull-request lane runs it only for visualization changes. |

## Fast-test duration policy

Fast-tier duration is gated in aggregate. In PR CI, the `core` aggregate runs
`verify-fast-duration` when the fast suite runs. It normalizes JUnit test
durations and compares the summed time of the tests it shares with the
committed baseline in `tests/fixtures/fast_tier_baseline/`. It blocks only when
**both** the summed ratio over shared tests exceeds **1.30** and the increase
exceeds **360 seconds**. The metric is summed normalized test time, not job
wall time or queue delay. PR samples are normalized with the runner
calibration factor; the pytest collection time is reported but does not scale
the samples.

Which tests a PR added is decided by base versus head, not by the committed
baseline. The `collect-fast-tier-base-ids` job collects the base tree once, unfiltered, with
`-p tests.utilities.marker_manifest` from a clean `git worktree add --detach` checkout
of the pull request's first parent with its own `uv sync`, before any PR test code
is imported. The manifest records every node ID with its markers; the base fast
set is the IDs marked `fast` and none of `slow`, `stress`, `resource_heavy` or
`live_integration`, the same set the fast marker expression selects. The job uploads
that manifest as the single artifact `fast-tier-base-ids-<pr>-<sha>`
(`base-manifest.json`, overwritten on rerun, kept 3 days). Head IDs come from the fast
run itself: the `scripts.fast_tier_calibration` plugin writes `fast-junit/head-ids.json`
(`collected` and `deselected` node IDs) once, from the xdist controller using what
the workers collected, so it matches what ran. It runs beside the test jobs, off the critical
path. Added is head minus base and removed is base minus head. An added and a
removed ID with the same test file name and the same name after the first `::`
are paired one-to-one as a move when the old ID is in the committed baseline, and
count as neither added nor removed; an unpaired new ID stays an added test; a moved
test is compared as a shared test, its PR time against the baseline time of the
old ID. Tests merged by other pull requests since the last baseline refresh are
present in base, so they are never charged to this PR. Added tests take their
time from the PR JUnit; an added ID with no JUnit record is listed and charged
0 s. A test measured in the PR JUnit that is in neither the baseline, the base
IDs nor the head IDs (for example collected only in the measuring environment)
is charged like an added test and listed separately as measured but not in the
collected head IDs; base IDs absent from the baseline stay uncharged because
they belong to other PRs. A paired new ID with no JUnit record is listed like an
added ID without one. Added-test time above 0.5 normalized seconds per ID enters
the effective sum of the ratio rule, so a large added test can block through that rule.
A test that is in base but absent from the committed baseline (merged by another
PR since the refresh) is not this PR's test: it stays out of the net, the bucket
and the budget, but its PR time above 0.5 normalized seconds also enters the
effective sum of the ratio rule, so slowing it can block. The report counts these
tests and their excess separately as tests merged since the baseline refresh. A
base ID absent from head counts as removed, and its baseline time is credited,
only when it is also absent from the PR JUnit; one still measured is treated as
shared, or as merged since the refresh when it is not in the baseline.

The net budget blocks: added normalized seconds minus the baseline time of
removed tests, plus the growth of paired moved tests over their old baseline
time, over 5.0 s fails the job. When the committed baseline manifest carries
`ceiling_state.over: true` the budget is 0 s, so any positive net blocks; when
`ceiling_state` is absent the 5.0 s budget applies. Every duration refresh
records `ceiling_state`.
The per-test bucket (an added fast test over 3.0 normalized seconds; over 1.0 s
warns), the marker-credit flag, the shared-growth flag and the 1.10 ratio rule
are report-only and never change the job outcome. The marker-credit flag fires
only when refusing credit for removed tests that stay collected under deselected
markers is what pushes the net over the budget. The step summary labels the net budget
blocking and the other rules report only.
The step summary shows the added, removed and moved counts, the slowest added
tests and the net.

`verify` also reads `quality/fast-duration-ceiling.json` (a missing or invalid
file, or one in other units than the baseline, rejects the run). The tier total
is the committed-baseline p50 over the base IDs that are in the baseline plus
this run's normalized time for base IDs absent from the baseline (tests other PRs
merged since the refresh, measured because they are also in head). When the run's
median per-test ratio is above 1, that measured time is divided by it, so a slow
runner does not raise the total. A ratio of 1 or below leaves it unchanged: dividing
by a small ratio would raise the total after a change that makes most tests faster.
Base IDs absent from the baseline and not measured count 0 s and are reported by count.
The summary shows the three parts separately.
A PR would block when its net added seconds (added minus removed baseline time
plus the growth of paired moved tests, reported as moved-test growth) are greater than zero
and the tier total plus that net exceeds the effective ceiling, which covers a
tier that is already over and a PR that crosses the ceiling itself. The ceiling
never blocks a PR whose net, including moved-test growth, is zero or negative;
the ratio rule still applies to every PR. The report and step summary show the tier total, the tier total plus the
net, the effective ceiling, the over flag and the net.
The refresh also uses the ceiling. Baseline seconds are in anchor-model units:
each run is divided by the speed factor of its CPU model, relative to the
reference model recorded in the manifest as the anchor. The ceiling is set in the
same units, so the two are compared directly with no conversion; a baseline
anchored on any other model, or a legacy baseline without a speed model, is
refused rather than converted. The ceiling file (schema 2) records the formula
(the baseline sum plus the headroom, rounded up), the anchor model, the source run
ids and total of the baseline it was computed from, and the commit of that
baseline. It is 2,221 anchor-model seconds: the 2,018.9 s baseline sum plus 10%,
rounded up, from twenty runs that all started after the fast tier was reallocated.
It replaces a ceiling set in calibration-reference seconds, whose conversion to
baseline units was only about 15% accurate.

The gate also fails when evidence is rejected, nothing is comparable, or fewer
than 95% of baseline test IDs are present. Inspect the `verify-fast-duration`
step summary and `fast-duration-verdict-<pr>-<sha>` artifact for the verdict,
calibration, sums and coverage. The source durations and calibration are in
`fast-junit-<pr>-<sha>`. Content-only heads without a fast run record
`not-applicable`; a title/body edit reuses a full CI result on the same head
instead of rerunning the measurement.

`fast-duration-baseline-refresh.yml` runs weekly and on manual dispatch. Its
fast job rebuilds the baseline from recent merged-PR artifacts through
`scripts/build_fast_duration_baseline.py`, checks it against current collection,
and opens a `chore/fast-baseline-*` PR when it changes. An independent job
refreshes medium-shard weights from successful Trunk runs. Both regenerate
`quality/docs-reference-inventory.json` before opening their PRs. The
`CROSS_SURFACE_BASELINE_PR_TOKEN` secret lets those PRs trigger normal CI;
the fallback `GITHUB_TOKEN` cannot trigger the normal downstream PR workflows.
These are reviewed baseline changes, not an automatic waiver for a failing PR.

In the pull request workflow, `ci-paths` flags a change under
`tests/fixtures/fast_tier_baseline/` in its `fast-baseline-changed` output,
computed from a `git diff` step that runs before any step that executes
repository scripts. Only then does `collect-fast-tier-ids` start; `tooling`
expects it to succeed when the flag is true and accepts it skipped when it is
false. `reproduce-fast-baseline` runs on every pull request and `tooling`
always requires it: it does nothing when the flag is false, and fails when the
flag is true and the collection did not succeed or when `ci-paths` did not
succeed. The reproduction reads the ceiling from the base commit.

The refresh also sums the refreshed baseline over the currently collected fast
tests and compares it with the ceiling, then records `ceiling_state` (`over`,
`total_seconds`, `ceiling_seconds`, `issue`) in the baseline `manifest.json`;
`reproduce-fast-baseline` rejects a malformed state and recomputes it from the
rebuilt baseline, the PR's collected ids and the base checkout's ceiling file,
failing when `over` or `ceiling_seconds` differ or `total_seconds` is outside the
gate tolerance (an over-ceiling baseline still reproduces). The manifest also
records each source run's `cpu_model` from `calibration.json`. When the sum is
over, the refresh still commits the baseline and opens or updates one issue
titled "Fast-tier duration is over its ceiling" that lists the collected tests
over 1.0 s p50 by seconds and attributes growth, including slowdowns of
existing tests, to the pull requests merged since the previous baseline. The
workflow never edits the ceiling: it changes only by hand, as a
soundness-reviewed change to `quality/fast-duration-ceiling.json`. A refresh that
moves the baseline onto new source runs leaves the ceiling in force and does not
fail the repository's ceiling reconciliation test, which compares the two files
only while they name the same source runs and always requires the same anchor
model and units. Moving the ceiling to a newer baseline is a separate by-hand edit
that updates the formula inputs and the baseline commit together.

The ceiling is in seconds on one CPU model, the `anchor` in
`quality/fast-duration-ceiling.json`. A refresh needs at least two source runs on
that model. With fewer, the ceiling check stops the refresh with "the baseline is
anchored on median" and opens no baseline pull request. Dispatch the refresh again
once newer merged pull requests have run on that model. Do not edit the ceiling
or its units to get past the error.

### Landing a refresh

One run can open two pull requests, `chore/fast-baseline-*` and
`chore/medium-durations-*`. Nothing merges them automatically. Just before it
opens its own pull request, each job looks for earlier ones of the same kind and
ends red if any is open, even one held on purpose. A new `chore/medium-durations-*`
pull request also closes the earlier ones. For each pull request:

1. Create a worktree at its head:
   `make worktree-create BRANCH=chore/land-<name> BASE=origin/<pr-branch>`.
2. From that worktree, run `make pr-arm PR=<n> WAIT=50`, then
   `make pr-status FOR=merged PR=<n>`. If the review marks the pull request too
   large, ask the owner for a stand-in review.
3. Leave the worktree, then remove it from a current checkout with
   `make worktree-finish WORKTREE_PATH=<path> EXPECTED_HEAD_OID=<head> PR=<n> APPLY=1 DELETE_BRANCH=1`.
   `PR=<n>` is needed because the local branch name differs from the pull request's.

If the "Fast-tier duration is over its ceiling" issue is open, close it by hand
once `ceiling_state.over` is `false` in
`tests/fixtures/fast_tier_baseline/manifest.json` on `develop`, and cite the
merged pull request. The workflow does not close it, because it ends before its
pull request merges.

Each refresh summary (job summary and pull-request body, produced by
`scripts/duration_refresh_report.py`) reports the `Run fast tests` step median
per CPU model for source pull-request runs and recent Trunk runs, the collection
time trend from `calibration.json`, and the normalized fast and medium sum trend
(fast: sum of per-test p50 seconds over the reference runner calibration; medium:
median over Trunk runs of the four shards' summed test seconds, each divided by
its own speed factor, the median of its tests' seconds over their committed p95
for tests above 0.05 s, recorded as `normalized_trend` in
`medium_shard_durations.json`; a run with a shard under 50 comparable tests is
skipped and counted). The medium job adds the medium path median (the
`medium-collect` job plus the slowest `medium-test` shard) and the medium growth
per merge commit: consecutive Trunk `t2-medium-nodeids` artifacts, added and
removed tests priced by their Trunk shard p50. The fast refresh opens, updates or
closes one issue titled "Normalized fast and medium duration sums are rising"
when the latest normalized sum is more than 15% above the median of the earlier
points; it stays silent until 4 weeks of normalized history (manifests that carry
`ceiling_state`) exist. This replaces the raw-median `trunk-duration-trend.yml`.

The earlier 0.5-second per-test budget and `duration_exempt` marker are retired.
Collection enforces the quarantine marker contract (owner, issue and unexpired
expiry) and skips quarantined tests outside T3.

## Liveness versus success

The `liveness` domain answers one question: did each scheduled workflow create a
scheduled run inside its cadence window. A recent scheduled run that failed,
timed out or was cancelled still counts as alive, because the schedule fired.
A green `t3:liveness` result therefore says nothing about whether the other
domains passed.

Execution success is reported separately. When the `report` job runs, it reads
the result of every domain job and opens, updates or closes one `t3:<domain>`
issue per domain, so a failed domain gets an issue whether `liveness` passed or
failed. The job runs under `if: always() && !cancelled() && (github.event_name == 'schedule' || github.ref == 'refs/heads/develop')`:
a cancelled workflow or a feature-branch `workflow_dispatch` skips it and never
mutates production `t3:*` issues. When it runs, the report script maps each job's
`needs.<job>.result`: `failure` creates or updates the domain issue, `success`
closes it, `cancelled` after a job has executed steps (such as a `timeout-minutes`
kill, which GitHub reports as `cancelled`) is elevated to a `timeout:<job>`
failure so timeouts open or update issues, while a queue-cancelled job with zero
executed steps only comments on an already-open issue, and anything else changes
nothing (see Issues below). When the report job
is skipped, only the run's own job results show a failure, and `liveness` still
catches a workflow that stops producing scheduled runs. Read overall nightly health from
the `t3:*` issues and the run's job results, not from the liveness line.
`tests/unit/scripts/test_scheduled_workflow_liveness.py` and
`tests/unit/workflows/test_nightly_t3_report_lifecycle.py` pin this contract.

## Issues

The final `report` job is the only job with `issues: write`. For each domain it
keeps at most one open issue carrying that domain's `t3:<domain>` label and adds
no other labels. The job reads each domain's result and decides as follows:

1. A failed domain with an open issue comments only when the failure signature
   differs from the latest `t3-signature` marker in the issue or its comments.
   Only markers from GitHub Actions count. The signature covers all failed
   cells, test IDs, qualification gate failures and timed-out jobs, even when
   only the first ten appear in the issue. Changed causes notify `joeharris76`.
   The reporter includes failed step numbers, not raw diagnostics. If GitHub
   cannot list jobs, it warns, reports known failures and fails the report
   if it cannot classify a cancellation. `throughput-cedardb` and `fullspec-cedardb` list
   their image mirror job and their database job separately, so a mirror failure
   and a database failure carry different signatures.
2. A failed domain with no open issue reopens the issue for that label that was
   closed most recently, if it was closed within the last 14 days, and comments
   on it. Otherwise it creates a new issue. Nightly T3, Docker integration,
   trunk UAT and TPC-DS official qualification all use this window and assign
   new and reopened incidents to `joeharris76`. Assignment failure warns but
   does not prevent reporting.
3. A passing domain closes its open issue with a link to the passing run
   only when its helper jobs also passed. The throughput status requires
   both engines to pass. A matrix needs a success for every configured leg.
   Repeated failures refresh a bot-authored issue body without a new comment.
   On human-authored issues, the reporter records new trunk sources and reruns
   in a comment without mentioning the owner. Only the latest develop run with verifiable recovery
   evidence can close issues. Retrying only the report can deliver missing
   notifications and closes. Rerunning validation cannot close incidents. Trunk UAT
   and TPC-DS qualification require manual closure until producer evidence
   can be independently verified. A passing job alone cannot close either incident.
   The reporter looks back up to 31 days for a successful shared delivery.
   Earlier job names that no longer match a domain get a separate incident
   for manual review. It restores missed failures before considering recovery, including
   failures from before a validation rerun. If it cannot read that history,
   it reports known failures but leaves issues open and fails the report.
4. A domain whose job result is `cancelled` after starting execution (such as a
   `timeout-minutes` kill) opens or updates its issue with signature `timeout:<job>`.
   A queue-cancelled job (zero executed steps) with an open issue gets one comment
   per run, "no verdict (cancelled or timed out)", and never creates, reopens, or
   closes an issue. The same distinction applies to image mirrors and helper jobs.
5. Skipping a required scheduled job fails the report. A deliberately skipped
   domain (drift on a non-Monday, or an unselected domain during single-domain
   dispatch) changes nothing. For drift the report log records the `drift-gate`
   selection, so a deliberate skip (`run=false`) is distinguishable from a failed selection.

Helper jobs report through the domain they serve. `drift-gate` is a leg of
`drift`: if it fails, `drift` is skipped without running, so the report opens
a `t3:drift` issue naming `drift-gate` as the failed job. `throughput-signal`
is a leg of `throughput`: if publishing the `nightly/throughput-uat` commit
status fails, the report opens a `t3:throughput` issue naming it. The browser
check is owned by the site repository and is not a domain here.

Each issue links to the failing run. Its artifacts are attached to that run.

## Owner response policy

Incident ownership runs every six hours and can be run manually on `develop`.
It assigns unowned GitHub Actions incidents to `joeharris76`, keeps existing
assignees, and links work in the BenchBox tracker. Standing digests, pull
requests and user issues are not incidents. Unknown bot reports need triage.

Respond on the issue within **24 hours**, including weekends. A comment from
an assignee or the designated maintainer, `joeharris76`, counts. Assignment
and automated comments do not.
Reopening starts a new window. Overdue responses appear in the workflow log.
For manually tracked work, include `#<number>` in the task title and the
canonical GitHub issue URL in its links so the job can find it.

A recurrence reuses outstanding work or links a new task to its predecessor.
Only an unclaimed, untouched routine task created by the job can finish
automatically, and only after the reporter records a verified scheduled
recovery. Review gaps, Trunk UAT, official TPC-DS qualification, disputed
evidence and manually managed tasks need explicit disposition.

- The owner of the failing area fixes the failure or reverts the change that
  caused it within one working day of the issue opening.
- If the cause is an external service, upstream release, or runner outage, the
  owner comments on the issue with the cause and the expected resolution date
  within the same working day.
- A maintainer adds the `release-blocking` label to an open `t3:*` issue when
  the failure affects what a release ships. An open issue with that label blocks
  the release until a passing nightly run or a merged fix closes it. The release
  manager checks for such issues (`gh issue list --label release-blocking
  --state open`) before cutting a release; `release-v2.yml` enforces the same
  check through `scripts/release_blocker_check.py` during admission.
- Do not quarantine a test to clear a red domain unless the test has an owner,
  an expiry, and a tracking issue.
