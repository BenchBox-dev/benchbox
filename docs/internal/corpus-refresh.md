# Public corpus refresh

The public corpus on `develop` goes stale when nobody *submits*,
not when CI stops running. Nightly tests do not publish bundles. This page
is the publication calendar.

## Cadence

Monthly, on the 1st at 07:00 UTC, via `.github/workflows/seed-corpus.yml`
(`schedule` plus the existing `workflow_dispatch`). Each run opens a PR
against `develop`. Merging that PR accepts the bundles; the next site-inputs
build picks them up.

Do not add a second nightly UAT gate for this. Generation already lives in
`seed-corpus.yml`; the schedule is what was missing.

## Recurring matrix

The workflow is the canonical matrix. It uses only local DuckDB, DataFusion,
Polars DataFrame, ClickHouse Local, CedarDB and Trino (the last two in pinned
containers) identities.
Cloud warehouses are not on this calendar.

| Benchmark | Scales | Platforms | Notes |
| --- | --- | --- | --- |
| TPC-H | 0.01, 0.1 | DuckDB, DataFusion, Polars-DF; Trino at 0.01 | Power phase only |
| TPC-H | 1.0 | DuckDB, ClickHouse Local, CedarDB | Full specification: power, 2-stream throughput, RF1/RF2 |
| TPC-DS | 1 | DuckDB, ClickHouse Local, CedarDB | Full specification: load, power, 4-stream throughput, maintenance |
| SSB | 0.01, 0.1 | DuckDB, DataFusion, Polars-DF; Trino at 0.01 | Power phase only |

The power-only TPC-H SF 1 and TPC-DS SF 1 cohorts published before
full-specification runs are not regenerated and stay at their published
bundles. A failed combined cell leaves its cohort below three identities, which
blocks the seed PR at the corpus validator. Dispatch a fresh run for the
affected benchmark and use the replacement PR. Do not rerun a producer job.

TPC-H SF10 / SF100 and extra TPC-DS platforms stay operator-run (too large
for a GitHub-hosted monthly job). They still publish through
`benchbox submit` as a PR against `develop`.

## Operator trigger

```bash
gh workflow run seed-corpus.yml
```

To seed one benchmark only, add `-f benchmark=tpch`, replacing `tpch` with the benchmark name.

The staging step stamps `producer: ci` in each bundle's manifest (`--producer ci`).
The seed PR's `results-data` job passes only after `verify-seed-intake.yml` matched the head with that
run's producer artifacts. The verifier accepts a run on `develop` from the schedule or a dispatch and
only on its first attempt, and gates nothing but `ci` claims; the PR branch is `chore/seed-corpus-<date>-<run number>`.
A seed PR whose files the review policy's `validated_additions` entry covers is reviewed on its metadata only; any other file in it gets a full review. See [Bundle producer](../agent/maintainer-bundles.md#bundle-producer).

After the develop PR merges, nothing else needs to run: `develop:results-data/` is
the only accepted corpus.

### Replacing a stale seed PR

Every seed PR regenerates `publication/ledger-seed.json`, `results-data/compliance-classes.json` and
`results-data/corpus-inventory.json`. When `develop` changes any of them before the PR merges, the PR
conflicts, and intake refuses a rebased or merged head: it requires a single commit on the merge-base
with `develop`, trailers naming the producer run, and bundle bytes that match that run's artifacts.
Do not rebase the branch. Re-cut instead, without re-running benchmarks:

```bash
gh workflow run seed-corpus.yml --ref develop -f recut_from_run=RUN_ID
```

`RUN_ID` is the stale PR's `Seed-Run` trailer, or its `Seed-Source-Run` trailer when the stale PR was itself a re-cut.

The new run skips benchmark generation. It builds its job matrix from the original source cells, not the current
seed matrix. Each job checks the retained artifacts against their recorded digests and publishes their files
unchanged. The `create-pr` job regenerates the three index files on current `develop` and opens a normal seed PR
with this run's branch name and trailers, which intake verifies like any other.
Close the stale PR once the replacement is open.

The source run must be a `seed-corpus.yml` run of this repository on `develop` from the schedule or a
dispatch, completed successfully (its `Open PR with seed corpus bundles` job succeeded) with at least one
cell that ran the benchmark, with unexpired artifacts. A re-cut run is therefore not a valid source for
another re-cut. Artifacts are retained for 14 days, so re-cut within that window or run a full seed. A source
from another workflow, branch or fork, an unsuccessful or incomplete source, or one with missing or expired
artifacts is refused before any copy jobs start. The run checks that each artifact was uploaded by the source
attempt and that the attempt stays current through publication. If a source bundle's cell was removed or its
plan capture mode changed on `develop`, run a fresh seed. If any planned upload is missing, no PR opens. The commit gains a
`Seed-Source-Run` trailer, and the PR body links the run that measured the bundles. Leave `benchmark` blank and do not combine `recut_from_run` with
`plan_capture_measurement`. A re-cut whose bundles already reached `develop` opens no PR.

Use a fresh dispatch for both measurement and re-cut. GitHub lists artifacts by
run, not by attempt. After a rerun, measure again instead of combining attempts.
Each re-cut status archive carries the source commit, run identities and original
artifact IDs and digests. Intake downloads the originals and compares each file,
including plans and status. The trailer alone is not proof. Re-cut a legacy wrapper from the original
measurement if its evidence is still available; otherwise measure again.
Official power-phase runs require plans even if the result omits its capture flag.

When the base commit changes, an old successful check cannot attest the new
base. Reopen an otherwise current seed PR to run verification on the new
base and run CI again. For a conflicting PR, use the re-cut procedure above.
A later failed or pending verification supersedes a previous success.
If recording the receipt fails, rerun the entire **Verify seed intake**
workflow, not just the failed job. Each verification attempt needs its own receipt.
An older workflow that changed plan requirements or has no reviewed compatibility
rule cannot justify missing plans. Remeasure those cells on the current producer.

`Seed intake handoff` runs when `CI` completes for a pull request. It requests
review only when the `results-data` job succeeded on the exact current head of
an open same-repository pull request against `develop` that adds files the
review policy leaves unread. It rechecks the pull request's head before
dispatch, so a failed job, a closed pull request, a fork, or a head that moved
since the job ran leaves the ordinary review path in place.

The seed workflow opens its pull request as a draft, and the review skips
drafts, so no review runs before `results-data` has passed. When the handoff
requests review for a draft on a `chore/seed-corpus-` branch, it first marks
the pull request ready. The first review on that head then finds
`results-data` green and reads the metadata only. A review that started first
would read the bundles as code, and a large seed would stop as too large to
review on that head. The handoff leaves any other draft alone.

## Freshness ownership

Freshness — whether the accepted corpus moved and when the ledger seed
must be regenerated — belongs to this flow, not to the ledger. The seed
(`publication/ledger-seed.json`) records the exact snapshot SHA it
validated (`source` plus `source_resolved_at/from` provenance). Ledger
interfaces never fetch, resolve, or reconcile freshness: `materialize`
reads bytes from the recorded SHA, and reproduction/validation passes
`--expect-source` with the recorded SHA so a moved mirror fails with an
actionable message instead of silently switching inputs.

Regenerating the seed against a new source SHA is a deliberate, reviewed
act (regenerate, inspect the union diff, commit). The cutover workflow's
regen-and-diff step is the loud detector: it regenerates from the live
ref, and any content drift against the committed seed means the mirror
moved and freshness must be revalidated through this flow. Generation
without `--expect-source` exists only for that detection step.
