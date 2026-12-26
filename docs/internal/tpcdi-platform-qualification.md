# TPC-DI platform qualification

This page defines when BenchBox supports an engine for TPC-DI, how a new engine
is qualified, and how a supported engine stays verified.

## Definition of supported

A SQL engine is supported for TPC-DI when all of these hold:

1. **Cross-engine equality at SF0.01.** A full TPC-DI run at SF0.01 on the
   engine exports a warehouse that equals DuckDB's export of the same input,
   row for row and value for value (`scripts/tpcdi/compare_warehouses.py`).
   Every admitted engine runs this check in CI. A container engine also needs
   its compose stack listed in `CI_COMPOSE_ENGINES`
   (`benchbox/core/tpcdi/ci_cells.py`).
2. **SF3 evidence.** One SF3 run on the reviewed code records:
   - the engine's own audit passing all 258 rows within two hours;
   - lossless equality with DuckDB's SF3 export over all 20 warehouse tables;
   - the visibility executions, beside the checks under
     [Data visibility](#data-visibility).

   The evidence is keyed by the executed-audit receipt digest, the ETL SQL
   digest, the engine version and the SQLGlot fork wheel. It is rerun only
   when one of those changes. The hosted `TPC-DI SF3 evidence` workflow
   produces it for every admitted engine; a new ETL SQL digest is accepted only
   from a green run of that workflow (see
   [Accepted digests](#accepted-digests)).
3. **Audit-modification proof.** Each declared audit modification:
   - changes the rendered audit SQL;
   - gives the same outcome as the original audit on every warehouse of the
     SF0.01 broken-warehouse matrix;
   - gives the same outcome at SF3 and SF5 on DuckDB.

   Agreement is approved in advance. Disagreement stops the engine.
4. **Review and publication.** The change merges with required CI and hosted
   review, and the engine's results are published through the normal
   publication path.

DataFrame modes run the unmodified audit in DuckDB over the exported Delta Lake
warehouse (audit engine `duckdb-export`) and meet the same export-equality
rule.

### Polars (DataFrame mode)

Polars runs the ETL through the shared expression layer over the native
generator's files, following the canonical ETL SQL statement by statement. The
transforms live in `benchbox/core/tpcdi/dataframe/family/` and import no engine
library (a test fails otherwise), so the same code runs on every engine of the
expression family. At each commit point (historical load,
incremental 1 and 2) the warehouse data, messages and audit inputs are written
to Delta Lake inside the timed phase. Visibility queries and the unmodified audit run in DuckDB over
the Delta tables (audit engine `duckdb-export`, untimed). The profile
(`polars_tpcdi_rewrites.py`) qualifies polars, deltalake and duckdb versions
together, and the SF0.01 CI step compares its export with DuckDB's. Publication
of Polars results is a separate step.

### DataFusion (DataFrame mode)

DataFusion runs the same expression-family transforms through its DataFrame
API, with the same Delta Lake warehouse and `duckdb-export` audit. No step may
fall back to SQL:
`tests/integration/core/test_tpcdi_dataframe_family_scale.py` runs the
benchmark with DataFusion's SQL entry points refusing every call. The profile
is `datafusion_df_tpcdi_rewrites.py`, separate from the SQL mode's profile, and
each mode accepts only its own evidence. Publication of DataFusion DataFrame
results is a separate step.

### pandas (DataFrame mode)

pandas runs the same transforms through `pandas_family_etl.py` and
`pandas_family_expr.py`, with the same Delta Lake warehouse and
`duckdb-export` audit. The profile is `pandas_df_tpcdi_rewrites.py`.
`tests/integration/core/test_tpcdi_dataframe_family_scale.py` runs the
benchmark with pandas' SQL readers and the other engines' contexts refusing
every call. Publication of pandas results is a separate step.

### PySpark (DataFrame mode)

PySpark runs the expression-family transforms through its DataFrame API, with
the same Delta Lake warehouse and `duckdb-export` audit. It writes Delta through
delta-rs, so no Spark Delta jar is needed. In local mode the adapter hands each
Arrow table to Spark as a Parquet file, because `createDataFrame` keeps every
row in the driver heap. The profile is `pyspark_df_tpcdi_rewrites.py`.
`tests/integration/core/test_tpcdi_dataframe_family_scale.py` runs the
benchmark with Spark's SQL entry points refusing every call. Publication of
PySpark results is a separate step.

### LakeSail (DataFrame mode)

LakeSail Sail 0.8.0 runs the expression-family transforms through the same
DataFrame API as PySpark, over Spark Connect, with the same Delta Lake warehouse
and `duckdb-export` audit. The server must be running before the benchmark
starts. When it listens on a loopback address, the adapter hands each Arrow
table to it as a Parquet file under the run's working directory. The profile is
`lakesail_df_tpcdi_rewrites.py`. The largest scale factor tested is 3.
Publication of LakeSail results is a separate step.

An engine whose own audit cannot finish within two hours, after approved
rewrites and standard tuning, is not supported. There is no DuckDB-export audit
fallback for SQL engines.

### Trino

Trino 484 runs TPC-DI in SQL mode on an Iceberg catalog. Staging data is loaded
as Parquet through external tables in a Hive catalog
(`source_catalog=hive`), so the server must read the BenchBox data directory at
the same absolute path as the client. The audit's UNION checks run as separate
statements (`split_audit_union_branches`). The 52-week market history window
takes a per-row day offset, because Trino rejects an interval that mixes months
and days. The largest scale factor tested is 3.

### Dask (DataFrame mode)

Dask runs the pandas transforms on four partitions on the default distributed
engine, and collects each step's output into one pandas frame for the Delta
commit. The adapter restores declared column types after shuffle, merge and
`drop_duplicates`, which return decimals and strings as objects on that engine.
The profile is `dask_df_tpcdi_rewrites.py`. On a 16 GB Linux host the
incremental updates took about 136 s and 139 s at scale factor 3, and 154 s and
155 s at scale factor 5, against about 1 to 2 s on DuckDB. The process tree
peaked at 5.5 GB at scale factor 3 and 8.1 GB at scale factor 5.

## Data visibility

While an incremental update runs, a reader can see part of a batch: some steps
applied and others not yet. TPC-DI clause 4.3.5.2 allows this. BenchBox does not
publish a batch as a whole.

`reader` below is
`tests/integration/core/test_tpcdi_concurrent_reader_visibility.py`, which runs
on DuckDB, DataFusion, ClickHouse Local, and the Polars, DataFusion, pandas,
PySpark and LakeSail DataFrame modes.

| Guarantee | Clause | Test that fails when it is broken |
| --- | --- | --- |
| A reader sees each step only before or after it | 4.3.5.2 | `reader`: `*_reader_sees_each_step_only_before_or_after_*` |
| Every account, trade, balance, holding and watch row has its customer and account | 4.3.3, 4.3.5.2 | `reader`: `*_follows_the_specification` |
| No table disappears and no committed row is lost, also after a mid-batch failure | 3.4.7.2, 4.3.5.8 | `reader`: `*_follows_the_specification`, `*_mid_batch_failure_*` |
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

## Accepted digests

The corpus rule checks three values in every TPC-DI bundle against append-only
lists of accepted values per platform and execution mode in
`benchbox/core/results/corpus_rule_data.json`:

- the executed-audit receipt (`executed_sql_sha256_by_platform`);
- the ETL SQL digest (`tpcdi_etl.accepted_sql_sha256`);
- the approved-modification sequence (`accepted_modification_sequences`).

`scripts/generate_corpus_rule_data.py --write` appends the current audit
receipt, modification sequence and SQL-mode ETL digest, and never removes an
entry. A bundle produced by an earlier BenchBox version therefore stays valid
after a SQLGlot update or an ETL change. Withdrawing an accepted value is a
deliberate hand edit with its reason in the pull request. A digest that a
published bundle uses cannot be removed.

A DataFrame ETL digest covers the DataFrame source files, so it changes with
ordinary code changes. It is not accepted in each code pull request:
`--write` and `--check` leave the list alone, and `--accept` appends the current
digests. Accept them before publishing results and before a release:

1. Run `uv run -- python scripts/generate_corpus_rule_data.py --accept` and
   open a pull request with the change.
2. CI checks that each added digest is the digest of the tree and runs the
   scale factor 3 evidence workflow for it, inside the required `core` check.
3. The pre-tag release check (`make release-check RELEASE_PRE_TAG=1`) fails,
   naming the platform and mode, while a current digest is not accepted.

**What you see when you run unaccepted code.** A TPC-DI DataFrame run from a
checkout of `develop` whose digest is not yet accepted finishes, but its result
reports `not_validated` with "The ETL provenance does not match the shipped
TPC-DI profile", and it cannot be published, submitted or ranked. This is
expected and is not a fault in the run.

The hosted TPC-DI jobs accept the digests of their own checkout before they run,
so new code is still tested. That edit is never committed. A bundle from such a
run is validated against the list on `develop` when it is submitted, so it is
refused unless its digest has been accepted there; the evidence artifact of a
run with an unaccepted digest is named with the suffix `-unaccepted`. The seed
corpus workflow never accepts a digest.

The SQL-mode ETL digest covers the ETL SQL files only, not the code that
publishes each step. A change to an engine's publish code is checked by the
reader tests and by the scale factor 3 workflow, which runs when those files
change, but it does not by itself invalidate accepted evidence.
For example, DuckDB keeps the ETL digest from before the trade-alert precision
fix, but DataFusion and ClickHouse Local do not, because the earlier SQL lost
trailing zeros on ClickHouse.

## Qualifying a new engine

1. Write the engine's profile (four strategies, named fork rewrites,
   registered audit modifications) and hooks (ingest, clone and swap, export,
   independent visibility session). Use only settings from
   `harness_settings()`, each proven necessary by a failing probe. Translator
   gaps are named fork rewrites, never per-platform SQL text.
2. Iterate at SF0.01 against the DuckDB export.
3. Open the pull request and get hosted review. For each blocking finding,
   state the impact removed and why the fix is the smallest that removes it.
   Look for a harness- or profile-level fix before one that needs a fork
   release.
4. Run SF3 once on the reviewed code through `make heavy-run`, and accept the
   new digests (see [Accepted digests](#accepted-digests)).
5. Run the audit-modification proof.
6. Merge, then publish the engine's results. The engine's `ENGINE_SETTINGS`
   entry in `benchbox/core/tpcdi/ci_cells.py`, part of the pull request, puts it
   in the seed matrix.

Engines are delivered in ordinary pull requests of one engine each. When an
engine gets stuck, try existing approved mechanisms first: registered rewrites,
the shadow-swap load strategy and standard tuning. Then allow up to three
documented fix attempts. After that the engine is set aside with its evidence,
and work continues on the others. Only cloud spend, a larger host, a new
TPC-DI-only setting or a semantics-changing audit modification needs the
owner.

## Reference warehouses

Retained DuckDB TPC-DI warehouse exports are the reference that other engines'
exports are compared against. They are exempt from per-session cleanup and
live outside the repository, one directory
per scale, each with an `export/` directory and a `provenance.json` beside it:

```text
~/Developer/benchmark_runs/tpcdi-reference/sf0.01/{export/,provenance.json}
~/Developer/benchmark_runs/tpcdi-reference/sf3/{export/,provenance.json}
~/Developer/benchmark_runs/tpcdi-reference/sf5/{export/,provenance.json}
```

`export/` is what `BENCHBOX_TPCDI_WAREHOUSE_EXPORT` writes: one Parquet file per
warehouse table (20 tables) and `manifest.json` with each table's `rows` and
`sha256`. A reference is kept only when DuckDB's run is PASSED with 258/258
audit rows.

### Provenance fields

`provenance.json` records:

- `benchbox_commit`: the clean develop commit that ran the pipeline;
- `benchbox_datagen_version`: the `benchbox-datagen` version that generated the source;
- `etl_sql_sha256`: digest of the ETL SQL the run executed;
- `executed_audit_sql_sha256` (the executed-audit receipt digest) and
  `original_audit_sql_sha256`;
- `audit` (`258/258`, status `OK`) and `result_status` (`PASSED`);
- `duckdb_version`;
- `manifest_sha256`: SHA-256 of `export/manifest.json`;
- `run_date_utc` and `host` (`uname -a`);
- `command`: the exact command;
- `source_data_sha256` (SF0.01, downsampled) or `source_report_sha256` (SF3 and above).

### Regeneration

Run on a clean checkout of develop, through the host lock, with a new dated
output directory:

```bash
OUT=$HOME/Developer/benchmark_runs/tpcdi-reference-scratch/sf3
RUN="BENCHBOX_OUTPUT_DIR=$OUT BENCHBOX_TPCDI_WAREHOUSE_EXPORT=$OUT/export uv run -- benchbox run --platform duckdb --benchmark tpcdi --scale 3 --phases generate,load,power"
make heavy-run HEAVY_ADMIT_WAIT=60 CMD="$RUN"
```

Use `--scale 0.01`, `3` or `5` for the other references. Check that the result is
PASSED with 258/258 audit rows, then move `export/` to
`~/Developer/benchmark_runs/tpcdi-reference-<YYYYMMDD>/sf<scale>/`, write
`provenance.json` beside it, and delete the scratch output (`datagen/`,
`databases/`, `results/`).

Each retained reference was built with `benchbox-datagen` 0.4.4. Version 0.4.5
produces identical staging data: the SF0.01 `source_data_sha256`, the SF3 and SF5
`source_report_sha256` and every per-file digest in the contract registry matched
(checked on 2026-12-20).

Regenerate when the shared ETL SQL digest or the source data digest changes.
Regeneration always
goes to a new dated directory and never overwrites an existing reference. Retire an old reference only after the platform comparisons
that used it are recorded.

Two SF0.01 runs of the same commit differ byte-for-byte in seven tables
(`DImessages`, `DimAccount`, `DimCompany`, `DimCustomer`, `FactCashBalances`,
`FactMarketHistory`, `FactWatches`) with equal row counts, and
they are equal under the order-insensitive multiset comparison in
`scripts/tpcdi/compare_warehouses.py` (`multiset_difference`). Compare
references by that check, not by file hash.

### Checks

Every table's SHA-256 must match its file:

```bash
uv run -- python - <<'EOF'
import json, hashlib, pathlib
d = pathlib.Path("~/Developer/benchmark_runs/tpcdi-reference/sf3/export").expanduser()
for n, e in json.loads((d / "manifest.json").read_text())["tables"].items():
    assert hashlib.sha256((d / f"{n}.parquet").read_bytes()).hexdigest() == e["sha256"], n
EOF
```

An export compared with itself is identical (exit 0), and a changed value is
reported (exit 1):

```bash
uv run -- python scripts/tpcdi/compare_cross_engine.py REFERENCE/export REFERENCE/export
```

Compare another engine's export with the reference:

```bash
uv run -- python scripts/tpcdi/compare_cross_engine.py REFERENCE/export OTHER/export
```

`compare_warehouses.py` also verifies the manifest checksums when it loads an
export.

### Audit modification proof

A platform's audit modifications are proven against a scratch copy of a
reference export. `--audit-modifications` fails, naming the modification, when
one leaves the rendered audit unchanged when applied alone. `--broken-matrix`
builds ten broken warehouses (empty, Batch 1 only, and each `Dim*` table
truncated), runs the original and modified audit on each in one invocation,
and fails on any disagreement. It also lists the modified audit pieces that no
broken warehouse made fail:

```bash
uv run -- python scripts/tpcdi/compare_warehouses.py REFERENCE/export --audit-only --broken-matrix --audit-platform datafusion
```

## Scope and delivery order

[The scope table](../../quality/tpcdi-scope-table.md) is the scope: it lists every platform in
the manifest with its TPC-DI disposition (supported, planned, family, blocked,
out, or not evaluated). It is generated from the manifest, the admitted
profiles and `benchbox/core/tpcdi/scope_dispositions.json`. Regenerate it with
`uv run -- python scripts/check_tpcdi_scope_table.py --write`; `make tpcdi-scope-table-check` fails on drift. A new
manifest platform appears as `not evaluated` until someone records a
disposition for it.

Removing the legacy DIGen generator comes before new engine work. TPC-DI
generation with a data organization option fails with an explicit error
naming plain generation until native organized generation exists.

Delivery has three steps:

1. Write the unadmitted profiles for the planned engines.
2. Run one discovery run over them to find the dialect gaps together, so the
   needed SQLGlot rewrites ship in one fork release instead of one per engine.
3. Admit engines in any order, one engine per pull request.

Measured engineering time for the first engines:

| Engine | Time | Span |
|---|---|---|
| ClickHouse Local | about 11 hours | dispatch to verified change |
| PostgreSQL | under one day | dispatch to a warehouse equal to DuckDB's |
| DataFusion | about 31 hours | including the shared engine interface it introduced |

The shared pull-request stage took about 39 hours for two engines, not counting
a 57-hour wait on a fork review. On that basis the seven SQL engines take
roughly three to four weeks, and the DataFrame modes two to four more.
