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
bundles. A failed combined cell does not block the seed PR: the cohort keeps its
ranks while two platforms remain. Rerun that cell to keep its platform in the
list.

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
from any run attempt, and gates nothing but `ci` claims; the PR branch is `chore/seed-corpus-<date>-<run number>`.
Each plan must carry the fingerprint version of the producer commit. When `develop` has since moved to
another version, intake cannot recompute those fingerprints and relies on the head matching the producer
artifacts byte for byte.
A seed PR whose files the review policy's `validated_additions` entry covers is reviewed on its metadata only; any other file in it gets a full review. See [Bundle producer](../agent/maintainer-bundles.md#bundle-producer).

After the develop PR merges, nothing else needs to run: `develop:results-data/` is
the only accepted corpus.

A seed PR cannot be rebased or have `develop` merged into it, because intake accepts only the
workflow's own commit. Merge an open seed PR before your own change to `publication/ledger-seed.json`,
`results-data/compliance-classes.json` or `results-data/corpus-inventory.json`. If a seed PR conflicts,
close it, dispatch a fresh seed, and state in the new PR why the results were measured again.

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
