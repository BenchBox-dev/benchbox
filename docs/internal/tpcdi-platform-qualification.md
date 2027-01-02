# TPC-DI platform qualification

This page defines when BenchBox supports an engine for TPC-DI, how a new engine
is qualified, and how a supported engine stays verified.

## Definition of supported

An engine and execution mode is admitted by one pull request, for that engine
and mode only, with required CI and a completed hosted review. All of these
hold:

1. **Equal to DuckDB at SF0.01.** On the merged head, the hosted cell's own
   audit passes all 258 rows and the 20-table comparison with DuckDB exits 0
   with 0 unaccepted differences
   (`scripts/tpcdi/compare_cross_engine.py`). CI runs this for every admitted
   engine.
2. **Readers see the warehouse as the specification requires.** The reader
   tests for the engine's publish method pass, with at least 20 reads
   overlapping the write (see [Data visibility](#data-visibility)).
3. **SF3 on hosted Linux.** On the merged head, the own audit passes all 258
   rows within two hours and all 20 tables equal a DuckDB run from the same
   data (`.github/workflows/tpcdi-sf3-evidence.yml`).
4. **SF5, or a stated limit.** A hosted SF5 run passes the same checks, or the
   site's TPC-DI guide names the largest scale factor that passed and why SF5
   failed.
5. **Audit changes are proven.** Audit SQL changes only through a named
   `benchbox-sqlglot` rule. The broken-warehouse matrix (28 cases) then has no
   disagreement, the original and changed audits agree on DuckDB at SF3 and
   SF5, and the published result lists each change (see
   [Audit modification proof](#audit-modification-proof)). A pull request that
   changes no audit SQL says so.
6. **What ran is recorded.** Site guide, changelog and scope table name the engine
   version that ran, not a range. The SF3 result is published, the engine's
   seed cell is on, and the recorded largest passing scale factor is current.

DataFrame modes run the unmodified audit in DuckDB over the exported Delta Lake
warehouse (audit engine `duckdb-export`) and meet the same rules. SQL engines
have no DuckDB-export audit fallback.

Durability (clause 3.4.6) is not claimed for an engine that keeps the warehouse
in memory. The site guide names those engines.

## Where each engine is defined

- SQL engines: the profile in
  `benchbox/sql_compat/rules/query_adapter/*_tpcdi_rewrites.py` and the hooks in
  `benchbox/platforms/*_tpcdi.py`.
- DataFrame modes: the shared transforms in
  `benchbox/core/tpcdi/dataframe/family/`, which import no engine library, plus
  each engine's profile and adapter.
  `tests/integration/core/test_tpcdi_dataframe_family_scale.py` runs them with
  the engine's SQL entry points refusing every call.
- CI and seed settings: `ENGINE_SETTINGS` in
  `benchbox/core/tpcdi/ci_cells.py`.
- Admitted versions and largest scale factors: the profiles, which generate the
  [scope table](../../quality/tpcdi-scope-table.md). Update the engine table in
  the [site guide](https://benchbox.dev/docs/benchmarks/tpc-di.html) by hand to
  match; it is in `docs/benchmarks/tpc-di.md` in `BenchBox-dev/benchbox-site`.

Trino reads staging data through a Hive catalog, so the server must see the
BenchBox data directory at the same absolute path as the client.

Dask incremental updates are far slower than DuckDB's: on a 16 GB Linux host
about 136 s and 139 s each at scale factor 3, and 154 s and 155 s at scale
factor 5, against about 1 to 2 s.

## Data visibility

Clause 4.3.5.2 allows partial batches to be visible:

> A subset of the transformed data may be committed into the Data Warehouse
> during the execution of any phase as long as all of the transformations on the
> subset have been completed, the rows are not ill-formed as described in clause
> 3.4.2.2, and the data dependencies described in Clause 4.3.3 are honored.

Clause 4.3.5.8 forbids hiding data that is already committed:

> Starting from the first Incremental Update phase, the Data Warehouse must be
> operational and accessible to Data Warehouse sessions that are not managed by
> the DI application.
>
> - The DI application may assume the Data Warehouse sessions that it manages
>   are the only sessions that may be updating or inserting data into the Data
>   Warehouse.
> - Data that has been committed in the Data Warehouse must remain visible to
>   other Data Warehouse sessions. DI applications may not temporarily remove
>   data from the Data Warehouse tables.

BenchBox therefore does not publish a batch as a whole. Publishing a step must
never hide a table, even briefly, and must keep its column definitions,
including NOT NULL. A BenchBox lock does not satisfy 4.3.5.8, which also covers
sessions BenchBox does not manage. An engine where a reader can find a table
missing or a committed row gone is not admitted.

`reader` below is
`tests/integration/core/test_tpcdi_concurrent_reader_visibility.py`. It fails if
fewer than 20 reads overlap the write, or if no single SELECT runs during a
publication. Its reader does not take the BenchBox lock.

| Guarantee | Clause | Test that fails when it is broken |
| --- | --- | --- |
| A reader sees each step only before or after it | 4.3.5.2 | `reader`: `*_reader_sees_each_step_only_before_or_after_*` |
| Every account, trade, balance, holding and watch row has its customer and account | 4.3.3, 4.3.5.2 | `reader`: `*_follows_the_specification*` |
| No table disappears and no committed row is lost, also after a mid-batch failure | 3.4.7.2, 4.3.5.8 | `reader`: `*_follows_the_specification*`, `*_mid_batch_failure_*` |
| A published table keeps the definition of the table it replaces | 4.3.5.8 | `test_a_published_table_keeps_the_definition_*` in `tests/unit/platforms/`, `*_publication_keeps_*` in `reader` |
| The visibility queries run in their own session | 7.3.7 | `tests/unit/platforms/test_datafusion_tpcdi.py`: `test_another_session_reads_and_writes_while_a_publication_is_in_progress` |
| Fact rows and fact rows joined to dimensions agree within one visibility query, for BenchBox's sessions | 7.3 | `test_a_visibility_statement_holds_back_the_next_publication` in `tests/unit/platforms/test_datafusion_tpcdi.py` and `test_clickhouse_local_tpcdi.py` |

On DataFusion and ClickHouse Local the last guarantee comes from a BenchBox lock
that makes visibility statements and publications exclude each other. It is not
a property of either engine, which do not give a statement with several tables
one snapshot. A session without the lock can see newer fact rows than dimension
rows.

ClickHouse commits an `INSERT ... SELECT` larger than about 1,048,449 rows in
several parts, and a reader can see some parts before others. Steps published
with `EXCHANGE TABLES` are not affected; the direct fact inserts are. Those stay
below that size at supported scales: a whole incremental batch has at most
19,900 source rows at SF3 and 33,455 at SF5.

## Qualifying a new engine

1. Write the engine's profile (four strategies, named fork rewrites,
   registered audit modifications) and hooks (ingest, clone and swap, export,
   independent visibility session). Translator gaps are named fork rewrites,
   never per-platform SQL text.
2. Run the SQL on a real engine and iterate at SF0.01 against the DuckDB export
   before opening the pull request.
3. Use only settings from `harness_settings()`, each proven necessary by a
   failing run. Ask the owner before adding a setting that only TPC-DI needs.
4. Get hosted review. For each blocking finding, state the impact removed and
   why the fix is the smallest that removes it. Look for a harness or profile
   fix before one that needs a fork release.
5. Run the hosted SF3 and SF5 checks, and the audit-modification proof if audit
   SQL changed.
6. Merge, accept the digests and publish (see
   [Publishing results](#publishing-results)).

Never weaken a test, comparison or audit to pass. When an engine gets stuck, try
registered rewrites, the shadow-swap load strategy and standard tuning, then up
to three documented fix attempts. After that, record the failing statement and
the next option, set the engine aside, and continue with the others. An engine
whose own audit cannot finish within two hours is not supported.

## Staying verified

The `paths` filter in `tpcdi-sf3-evidence.yml` starts an advisory check, not
necessarily a comparison. `scripts/tpcdi/evidence_rules.py` selects the union
of engines affected by the changed paths, including both sides of a rename.
Unrelated changes stop before the matrix. Shared inputs such as the schema or
DuckDB reference, and unrecognized TPC-DI modules, run all admitted engines.
Manual dispatch runs all engines at the requested scale (3, 5 or 10).

When a pull request adds an accepted ETL digest, `ci.yml` requires SF3 evidence
inside `core`. The advisory check validates the addition and leaves the matrix
to required CI. If the only change appends current digests to existing lists
for admitted DataFrame engines in `corpus_rule_data.json`, only those engines
run. A SQL digest or any accompanying source change runs all engines. An
invalid addition fails the check.

### Accepted digests

The corpus rule checks three values in every TPC-DI bundle against append-only
lists of accepted values per platform and execution mode in
`benchbox/core/results/corpus_rule_data.json`:

- the executed-audit receipt: the audit SQL digest paired with its
  approved-modification sequence (`accepted_audit_receipts`).
- the ETL digest (`tpcdi_etl.accepted_sql_sha256`);

`scripts/generate_corpus_rule_data.py --write` appends the current audit
receipt, modification sequence and SQL-mode ETL digest, and never removes an
entry, so bundles from earlier BenchBox versions stay valid. Withdrawing an
accepted value is a deliberate hand edit with its reason in the pull request. A
digest that a published bundle uses cannot be removed.

A DataFrame ETL digest covers the DataFrame source files, so it changes with
ordinary code changes. `--write` and `--check` leave that list alone, and
`--accept` appends the current digests. Accept them before publishing results
and before a release:

1. Run `uv run -- python scripts/generate_corpus_rule_data.py --accept` and
   open a pull request with the change.
2. CI checks that each added digest is the digest of the tree and runs the SF3
   workflow for it, inside the required `core` check.
3. The pre-tag release check (`make release-check RELEASE_PRE_TAG=1`) fails,
   naming the platform and mode, while a current digest is not accepted.

A TPC-DI DataFrame run from a checkout of `develop` whose digest is not yet
accepted finishes, but reports `not_validated` with "The ETL provenance does not
match the shipped TPC-DI profile", and cannot be published, submitted or ranked.
This is not a fault in the run. Hosted TPC-DI jobs accept the digests of their
own checkout before they run, without committing that edit, and name the
evidence artifact with the suffix `-unaccepted`.

The SQL-mode ETL digest covers the ETL SQL files only, not the code that
publishes each step. A change to an engine's publish code is checked by the
reader tests and the SF3 workflow, but does not by itself invalidate accepted
evidence.

### Publishing results

Results are published by the seed corpus workflow
(`.github/workflows/seed-corpus.yml`), which runs monthly or on dispatch. It
runs one cell for each admitted engine from its `ENGINE_SETTINGS` entry, checks
the bundles and opens a pull request with them. It never accepts a digest, so
accept digests first. It fails when a requested TPC-DI cell did not run.

**StarRocks 4.1.8:** Keep the existing TPC-DI score and support listing with
the [concurrent read limitation](https://github.com/StarRocks/starrocks/issues/88425).
`SEED_HOLDS` in `benchbox/core/tpcdi/ci_cells.py` keeps StarRocks out of the
seed workflow. Do not merge a PR that publishes a new StarRocks TPC-DI result. Keep the
engine in qualification and leave the reader assertion unchanged. The
[isolated reproduction](https://github.com/BenchBox-dev/BenchBox/actions/runs/52149314651)
returned a new count with an old maximum batch ID during an append, even
though all final tables were correct. A successful retry does not clear the
hold. The existing score is an exception, not evidence that the issue is
fixed. Before publishing a new score, verify the fix with the same
`COUNT(*)` and `MAX(batchid)` query during repeated concurrent appends.

**Doris 4.0.3:** A [concurrent read](https://github.com/BenchBox-dev/BenchBox/actions/runs/52218165712/job/161478599562)
failed with error 1105 (`errCode = 2` with no detail) during `INSERT OVERWRITE`.
The frontend reported a `NereidsException`, but the underlying cause is unknown.
Keep the failed run and the frontend diagnostics. Match the statement and
query ID to the preceding planner warning on the same worker. Do not retry
the read or accept a failed run. This limitation does not cover other errors.

## Reference warehouses

The hosted checks compare each engine with a DuckDB run made in the same
workflow. To inspect a difference or prove an audit modification, export a
DuckDB warehouse with `BENCHBOX_TPCDI_WAREHOUSE_EXPORT` (one Parquet file per
table and a `manifest.json` with checksums) and compare against it:

```bash
uv run -- python scripts/tpcdi/compare_cross_engine.py REFERENCE/export OTHER/export
```

Two DuckDB runs of one commit differ byte for byte in some tables, so compare
warehouses with that script, not by file hash.

### Audit modification proof

A platform's audit modifications are proven against a scratch copy of a DuckDB
export. `--audit-modifications` fails, naming the modification, when one leaves
the rendered audit unchanged when applied alone. `--broken-matrix` builds 28
broken warehouses (table-level and targeted row-level damage), runs the original
and modified audit on each in one invocation, and fails on any disagreement. It
also lists the modified audit pieces that no broken warehouse made fail:

```bash
uv run -- python scripts/tpcdi/compare_warehouses.py REFERENCE/export --audit-only --broken-matrix --audit-platform datafusion
```

PostgreSQL and Trino run the audit's `UNION` branches separately. The proof
uses the same sequence when `--audit-platform` selects either engine or the
change list includes `split_audit_union_branches`. It removes duplicate rows
as `UNION` does. The proof's SQL hash identifies the combined DuckDB text;
the platform receipt covers the actual ordered statements and supporting SQL.

Current proofs, all on `benchbox-sqlglot` 30.41.0.9 except PostgreSQL and
Databend, whose change lists were proved with the equal-key join rewrite before
its release. Each has 28 matrix cases
and SF3 and SF5 comparisons with no disagreement. The original audit SQL hash is
`50040bd2c6d8`; hashes are the first 12 characters.

| Change list | Modified SQL hash | Matrix run | SF3 and SF5 run | Modified pieces no broken warehouse failed |
| --- | --- | --- | --- | --- |
| DataFusion, StarRocks, Doris, PySpark SQL | `d17ba825c6e2` | 52002044889 | 52002044889 | none |
| CedarDB | `3e24cdaca352` | 52003452567 | 52002044889 | DimAccount inactive customers |
| PostgreSQL | `d04dd900c450` | 52044192479 | 52044192479 | DimAccount inactive customers |
| Trino | `6136ef5bb769` | 52003452567 | 52002044889 | none |
| Databend | `27f4e8ac3658` | 52044192479 | 52044192479 | none |
| ClickHouse server and ClickHouse Local | `09f56c1485fc` | 52003452567 | 52002044889 | DimAccount inactive customers |

No broken warehouse can fail "DimAccount inactive customers": the official
audit query keeps only groups with fewer than one row, and no group has fewer
than one, so it reports OK for any data. This is why the matrix has no case for
it.

These proofs run DuckDB's rendering of each change list. A list needs a new one
when its modified SQL hash changes.

An engine's own executed audit SQL receipt can change while that hash does not.
Such a change also needs a review of the diff of the engine's rendered audit SQL,
and, when the diff touches a predicate, a broken-warehouse check on that engine
itself.

## Scope

[The scope table](../../quality/tpcdi-scope-table.md) is the scope: it lists
every platform in the manifest with its TPC-DI disposition. It is generated from
the manifest, the admitted profiles and
`benchbox/core/tpcdi/scope_dispositions.json`. Regenerate it with
`uv run -- python scripts/check_tpcdi_scope_table.py --write`;
`make tpcdi-scope-table-check` fails on drift. A new manifest platform appears
as `not evaluated` until someone records a disposition for it.
