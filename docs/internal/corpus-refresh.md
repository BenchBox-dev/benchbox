# Public corpus refresh

The public corpus on `published-results` goes stale when nobody *submits*,
not when CI stops running. Nightly tests do not publish bundles. This page
is the publication calendar.

## Cadence

Monthly, on the 1st at 07:00 UTC, via `.github/workflows/seed-corpus.yml`
(`schedule` plus the existing `workflow_dispatch`). Each run opens a PR
against `develop`. Merging that PR triggers
`sync-results-data-to-published.yml`, which opens a mirror PR onto
`published-results` and merges it once `corpus-mirror/validate-bundles`
passes and the proposal is fresh.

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
blocks the seed PR at the corpus validator; rerun that cell before merging.

TPC-H SF10 / SF100 and extra TPC-DS platforms stay operator-run (too large
for a GitHub-hosted monthly job). They still publish through
`benchbox submit` onto `published-results`, as in PR #1786. Those direct
operator submissions remain archive-only unless a separate reviewed PR
promotes them into `develop`'s curated release-preview corpus.

## Operator trigger

```bash
gh workflow run seed-corpus.yml
```

To seed one benchmark only, add `-f benchmark=tpch`, replacing `tpch` with the benchmark name.

After the develop PR merges, confirm that the mirror workflow merged its PR
onto `published-results`. `corpus-drift-check.yml` remains the loud canary if
a push-triggered mirror is dropped.

The mirror workflow captures the accepted `published-results` commit before it
builds its union overlay and compares that ref again before pushing the draft
branch. If the accepted branch moved during the run, the workflow reports both
SHAs, opens no stale mirror PR, and must be rerun after the accepted
publication settles. This is a freshness/reconciliation check; it does not
change the immutable snapshot used to reproduce an existing ledger seed.

Scheduled seed PRs start as drafts. After `Verify seed intake` succeeds,
`Seed intake handoff` checks the receipt against the live head and base.
If the draft is still current and has no owner hold, it marks the PR ready
to start ordinary hosted review. The verifier does not approve the PR.

If the base advances before review, keep the PR unarmed. With the producer
artifacts retained, close and reopen the draft at the same head to request
verification against the current base. Do not merge `develop` into the seed
branch: its single parent must remain the producer commit. If a newer base
changed the corpus inputs, use ordinary full review or wait for the next seed.
A manual producer run does not qualify as scheduled intake.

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
