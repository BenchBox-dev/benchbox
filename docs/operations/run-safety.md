<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Run safety: billable platforms, driver installs and --force

## Billable-platform acknowledgement

`benchbox run`, `benchbox run-official` and `benchbox compare` refuse a non-interactive run of a billable platform
(registry category `cloud`, or a managed deployment) with exit 6 unless `--acknowledge-billable-platform` or
`BENCHBOX_ACKNOWLEDGE_BILLABLE_PLATFORM=1` is set. The refusal happens before any adapter, credential read or
connection. A terminal session is not prompted. The acknowledgement and its source are recorded in the result bundle.
The flag is a statement of intent, not an access control.

A local deployment that you name explicitly needs no acknowledgement. This applies to `firebolt:core`, which runs
against a Firebolt Core server that you host. Plain `firebolt` and `firebolt:cloud` still need it, and so does a
comparison that also includes another billable platform.

Paths outside the guard, by decision:

| Path | Why it is not guarded |
|---|---|
| `run --dry-run` | It previews configuration. It reads `~/.benchbox/credentials.yaml`, installs no package and makes no Databricks network call. |
| `setup --validate-only`, `setup --diagnose` | Connecting is their purpose. A Snowflake check can resume a suspended warehouse. |
| Remote `start_benchmark` | Gated only by the operator allow-list; the acknowledgement is not plumbed through it. |
| `shell` with an `md:` MotherDuck path | The user asked for that connection. |

Local MCP `run_benchmark` is guarded.

## Driver auto-install

`--platform-option driver_version=X` selects an exact driver version. The value must be a valid package version
(for example `1.2.3`); anything else is refused before it reaches an installer.

When the installed driver differs from the requested version and no isolated runtime matches, BenchBox can install
the requested version with `uv pip install` or `pip install`. This happens only when `driver_auto_install=true` is
passed as a platform option or `BENCHBOX_DRIVER_AUTO_INSTALL=1` is set. BenchBox prints the exact
`package==version` and the target interpreter to stderr before it installs.

In a non-interactive session (stdin or stdout is not a terminal, or `BENCHBOX_NON_INTERACTIVE` is set) the platform
option alone is refused with exit 6; set `BENCHBOX_DRIVER_AUTO_INSTALL=1` to allow the install. A dry run never
installs a package. If a requested driver is missing or mismatched, or BenchBox cannot build the benchmark,
platform adapter, queries or schema, the command exits with an error before saving preview files.
Use `--phases generate` for a data-only preview without a platform. Load-only previews can also have no queries.
Optional tuning and resource estimates can report warnings without stopping the preview.

`benchbox platforms install` prints installation instructions only; it never installs.

## DuckDB version isolation

An isolated DuckDB runtime is a virtualenv under a directory listed in `BENCHBOX_DRIVER_RUNTIME_ROOTS` (default
`benchmark_runs/driver_envs`) whose installed `duckdb` matches `driver_version`. DuckDB is a native module that
cannot be reloaded in a running process, so the requested version must be the first DuckDB the process loads.
Platform detection and the DuckDB adapter therefore avoid importing it until the adapter is created. If another
DuckDB was already loaded, the run fails with an error naming the loaded version and path instead of continuing on
the wrong one.

## What --force deletes

| Value | Local data | Target database |
|---|---|---|
| `datagen` | Regenerated, overwriting existing files | Deleted before the run (same as `--platform-option force_recreate=true`) |
| `upload` | Untouched | Untouched; data is re-uploaded to remote storage even if a valid copy exists |
| `all` or `datagen,upload` | As `datagen` | As `datagen`, plus the re-upload |

Deleting the target database means: a local database file or directory is deleted; on a remote platform the database
is dropped, except Snowflake (drops this benchmark's tables, clears its tuning records, keeps the database) and Databricks
(empties this benchmark's tables, clears its tuning records, keeps the schema). If other tables remain there, both keep the
note of which of them were tuned or refreshed, so later runs do not trust those tables. Platforms that cannot drop a database refuse the run instead.

Use a dedicated database or schema that contains only disposable benchmark data. A server can let a login drop a
database but hide some of its tables from that login. BenchBox cannot protect objects it cannot see. This also applies
when a run replaces an incomplete load without `--force`. If you cannot confirm that the login sees the whole target,
choose a new, empty target instead.

A forced run checks the target before it drops anything. If the check finds something that does not belong to this
benchmark, the run stops, names it and changes nothing. It also stops, changing nothing, if
BenchBox cannot check whether the database exists or cannot list what it holds. To delete everything anyway, add
`--platform-option drop_unrelated_tables=true`. This applies to local database files too. A local file that BenchBox
cannot inspect, because it is corrupt or another process has locked it, is deleted by `--force datagen` alone only when
it is inside the BenchBox output directory. Anywhere else the run stops and leaves it unchanged: delete the file
yourself, or add the option. BenchBox's own bookkeeping and marker tables are not counted as unrelated. Databricks and
Snowflake reset only this benchmark's tables, so they keep other tables with or without the option.

What the check looks for:

| Target | Checked | Not checked |
|---|---|---|
| SQLite file | Tables, views and triggers. Names starting `sqlite_` are SQLite's own. | |
| DuckDB file | Tables and views in every schema, macros and sequences | Custom types |
| DuckLake | Tables and views in every schema, and files in the data folder that the catalog does not list. A cloud data folder is never cleared. | Macros |
| ClickHouse Local directory | Tables and views in every database, and files BenchBox or chDB did not create at the top of the directory | Functions; files inside the chDB folders |
| DataFusion and Polars working directory | Everything in the directory. Only this benchmark's Parquet tables are accepted. | |
| PostgreSQL and its extensions | Tables, views, standalone sequences, functions and procedures in user schemas, excluding objects installed by extensions | Custom types and aggregates |
| CedarDB, Redshift, Synapse | Tables and views in every schema | Functions, sequences, types |
| BigQuery dataset | Tables and views | Routines, models |
| Trino, Presto, StarRocks and other servers | Tables and views in the target database or schema | Functions and other objects |

Objects that are not checked are deleted along with a database, schema or dataset that is dropped.

Some platforms never drop anything, so a forced run stops there: Firebolt Cloud (BenchBox cannot create a database
again), TigerData (`timescaledb:cloud`) and Firebolt Core, Velox, InfluxDB, MotherDuck, Snowpark Connect, Athena for Apache Spark, Amazon EMR
Serverless, AWS Glue, Google Dataproc, Google Dataproc Serverless, Fabric Lakehouse, Fabric Spark, Fabric Warehouse,
Onehouse Quanton and Synapse Spark.

Without `--force`, a local DuckDB, SQLite or ClickHouse database that cannot be reused is deleted and rebuilt only if it
holds a BenchBox marker (written when BenchBox starts loading an empty database) or is empty. Otherwise the run stops
and names the file. Incomplete or incompatible databases made by earlier versions have no marker, so they need
`--force datagen` once. So do TPC-DS, Write Primitives and Metadata
Primitives databases from earlier versions, even complete ones.

The same rule protects a database on a server. Without `--force`, BenchBox drops and rebuilds a server database only if
it holds the marker, which there is a table named `benchbox_database_marker`. BenchBox creates that table only when it
starts loading a database that holds no other tables. A table named `benchbox_tuning_metadata`, which tuned runs write,
does not count as the marker. Without the marker the run stops, names the database and changes nothing. This matters when
the database holds your own tables under names the benchmark also uses, such as `orders`.

BenchBox also stops, and changes nothing, if a table holds more rows than the run loads, even if the database holds the
marker. The extra rows may be yours, or the database may come from a run at a larger scale. Use another database, or
`--force datagen` to delete and rebuild this one. A database with too few rows, for example after an interrupted load, is
still rebuilt without `--force`. BenchBox says so before it deletes anything, because rows you changed or added are lost.

This check cannot see every added row. It knows the row counts of TPC-H, Join Order and some TPC-DS and SSB tables. It
allows a difference of 0.5% for TPC-H `lineitem` and 20% for TPC-DS and SSB, so a few added rows there go unnoticed. For
other tables and benchmarks it only checks that a table is not empty. A database that refresh functions or data
maintenance changed follows its own rule: BenchBox rebuilds it only if it is a file in the BenchBox output directory.

A complete database without a marker is still reused. On Snowflake and Databricks, a tuned one that an earlier version
loaded into a schema shared with other tables needs `--force datagen` once. Athena is the exception for tuned and external runs, because
BenchBox cannot store there how a database was tuned: a tuned run needs `--force datagen` each time, and an untuned run
reuses a complete database with a warning.

If BenchBox cannot write the marker, it warns, and replacing an incomplete database there needs `--force datagen`. That
is always so on Athena, and on Azure Synapse with a schema other than `dbo`. Velox and Firebolt cannot drop a
database, so there the message tells you how to remove it yourself.

ClickHouse server is stricter: an untuned run never replaces a database that holds tables, marked or not, without
`--force datagen`.

Databricks and Snowflake keep the database or schema and reset only this benchmark's tables in it, under the same rule.
If it holds other tables but none with this benchmark's names, the run loads into it and leaves the other tables alone.
It is not marked then, so replacing that load needs `--force datagen`.

Databricks checks the type of every table before it empties any, because emptying an external table can delete its data.
A native run stops and changes nothing if a table it would empty is not a managed table, for example your own external
`orders` table, or if the type cannot be read. An external run also stops, changing nothing, if a table with one of this
benchmark's names is a managed table: drop it yourself or use another schema. It never empties an external table, and
keeps or refuses it under the external-table rule. The only tables it clears are BenchBox's own bookkeeping tables.

Do not keep your own tables or rows in a database or schema that holds the marker. BenchBox treats a marked database as
its own, so a table you add later under a name a benchmark uses can be replaced or dropped without `--force`, and so can
added rows that the check above does not notice.

If the server rejects the table listing, the run stops and changes nothing. A successful listing can still omit
tables hidden by access rules. A BenchBox marker does not prove that the listing is complete.

Fabric Warehouse and Snowpark Connect apply the rule before they load: without the marker, a schema that holds tables
with the benchmark's names stops the run, even if the data is complete. Both refuse `--force datagen`, so after loading
with an earlier version use an empty schema. A marked schema is reloaded on each run. A schema that holds other tables
is not marked, so a second run there stops too.

Ownership and row counts are separate checks. A marker does not allow a normal run to discard a table that
exceeds its expected row count, even when another table is missing. Use a new target if you need to keep the
data. On services that refuse `--force datagen`, use an empty schema or database instead.

If a ClickHouse Cloud reset stops after deleting the database, check the endpoint and database name. Ask
your administrator to recreate the missing database before you retry. A new run does not create a missing
database automatically.

Local Spark can lose the catalog when the process stops while keeping the table folders. Before clearing
those folders, BenchBox checks the row counts where a range is known. It reads Parquet and ORC file metadata
or the current Delta or Iceberg snapshot. It ignores unfinished Spark task output in `_temporary`.
If the files cannot be checked, use a different warehouse, or back up the data and use `--force datagen` to rebuild.
BenchBox does not remove a table through a symbolic link.

QuestDB applies the same rule to its one database before it drops or creates a table. A complete load from an earlier
version is reused only if every money column already has the expected `DECIMAL` type. Versions before 0.6.1 stored money
as `DOUBLE`, so those loads must be replaced: use `--force datagen` once, which replaces only this benchmark's tables.
While the database also holds other tables it is not marked, so each reload there needs `--force datagen`.

## Changing the file layout needs an explicit reload

**Warning:** regenerating files does not reload a database. If the files to load differ in number, compression, sorting,
partitioning or table format from those a database was loaded with, the run stops before any query runs and leaves the
database unchanged. The number of files also depends on generation parallelism. The run stops again on every retry, even
though the new files already exist. To load the new files, add `--platform-option force_recreate=true`, which keeps the
generated files and applies the same checks as a forced run above. `--force datagen` also reloads, after generating the
files again. A run with the same files reuses the database.

A run that only executes queries, with no `--file-layout`, sorting or `--table-format`, uses the database as it is.
BenchBox records the loaded layout in the `benchbox_tuning_metadata` table of the target. External tables read their
source directly and do not require a database reload for layout changes. A database without that record,
such as one an earlier version loaded, is reused only by a run that names no layout; otherwise it needs one explicit
reload. Athena, DataFusion, Polars, InfluxDB and QuestDB cannot store the record. On those platforms, BenchBox refuses
reuse when you specify a layout and cannot detect a layout change you do not specify. For databases that BenchBox does
not drop, including managed ones, follow the error message to remove or reset the database yourself.

benchbox 0.6.0 recorded its tuning before it loaded data, so a database from it cannot show that the load finished. When
a run requests table sorting, clustering, partitioning or distribution, BenchBox leaves such a database unchanged and
stops. Reload it as the error message says. A run without these table tunings decides as it does for other databases.

## Generation time estimate

Before TPC-H or TPC-DS data generation, and before TPC-H or TPC-DS query generation, BenchBox prints a rough estimate
read from `benchbox/core/generation_estimate.json`, which holds wall times measured with `benchbox run --phases
generate` (parquet), `qgen` and `dsqgen` on a darwin-arm64 Apple M4 (10 cores, 16 GiB) at commit 93f336032a, with the
host's one-minute load average below 3 at the start of every measurement. The TPC-H data generation figures at scale
0.01 and 0.1 were measured again the same way after BenchBox began starting at most four `dbgen` processes below scale
1; those two points carry their own `measured_at_commit`:

> Rough estimate: generation will take about {estimate} (measured on {host_class} at scale {scales}{extrapolated_note}).

Data generation was measured at scale 0.01, 0.1, 1 and 10; TPC-H query generation (all 22 queries) at scale 1, 10, 100
and 1000; TPC-DS query generation (all 99 queries) at scale 1, 100,
1000, 3000 and 5000. Between measured scales the estimate interpolates linearly. A scale above the largest measured one
scales the largest measurement linearly, and the line says so (`; extrapolated for scale 100, above the largest measured
scale 10`). The figures describe that host class; other hardware will differ. No estimate is printed for benchmarks
without measurements. The same line is shown by the dry run, the interactive configuration preview and the interactive
scale prompt, so every surface that talks about generation time reads this one measured source. The whole-run "Est. Time"
ranges of the prompt and the dry run are run time, not generation time, and are unchanged.

When a run limit is set and is shorter than the estimate, the run also prints:

> The run limit of {limit} seconds is shorter than the estimated generation time of about {estimate}.

Nothing is printed when no limit is set or the limit is larger. The limit is not changed.

## Run time limit and remote work

When a run time limit is set (`--timeout`, `execution.timeout_seconds`, `timeout_seconds=`), BenchBox warns once for
every platform in the registry category `cloud`. No warning is printed without a limit (unset or `0`), and
none for a local platform. Cleanup is implemented for Onehouse Quanton, Google BigQuery, Amazon EMR Serverless, AWS Glue,
Google Dataproc, Google Dataproc Serverless, Amazon Athena, Amazon Athena for Apache Spark, Databricks (SQL), Starburst,
Azure Synapse, Microsoft Fabric Warehouse, Fabric Lakehouse, Fabric Spark and Synapse Spark; those platforms print:

> A run time limit is set. If the run times out, BenchBox will try to cancel the work it started on {platform}. This cleanup has not been checked against the live service, so work may keep running and billing.

Every other cloud platform prints:

> A run time limit is set. If the run times out, work BenchBox started on {platform} may keep running and billing: BenchBox cannot cancel it on this platform.

Cleanup is verified with stubbed clients on every platform that has it. Only BigQuery has also been checked live: a
query started through the adapter and cancelled by `cancel_remote_work` ended as `stopped` ("Job execution was
cancelled: User requested cancellation") with nothing billed, and a TPC-H run stopped at its limit exited with code 124
and left no job running. On the other platforms, work may keep running and billing after a timeout until a live check
has been done.

On the cursor-based platforms (Synapse, Fabric Warehouse, Fabric Lakehouse, Databricks SQL, Athena and Starburst) and
on BigQuery, the cleanup covers the queries BenchBox ran through `execute_query`. Load and DDL statements (for
example `COPY INTO`, `INSERT` and `CTAS`) are not cancelled, so a run that times out while loading data can leave them
running and billing. Databricks in DataFrame mode cannot cancel work and prints the cannot-cancel warning, as the
Databricks DataFrame row of the table says.

The cleanup starts when the run times out: when the timeout is recorded, or when the limit passes, whichever comes
first. It calls one hook, `PlatformAdapter.cancel_remote_work`, on each adapter the run created. An adapter cancels
only what this run started and has not seen finish: Onehouse jobs and a cluster it provisioned itself, BigQuery query
jobs, EMR Serverless job runs and an application the run created, Glue job runs, Dataproc jobs and an ephemeral
cluster the run created, Dataproc Serverless batches, Athena queries, Athena Spark calculations and the session the
run started, Databricks SQL, Starburst, Synapse, Fabric Warehouse and Fabric Lakehouse statements, and Fabric Spark and
Synapse Spark statements and the Livy session the run created. It never stops a warehouse, application, cluster or
session that existed before the run. The
run waits for the cleanup only until 5 seconds before the 30-second grace ends, so a run that stopped cleanly still
exports its full result. The hard stop waits only for what is left of that time. The 30 seconds are not an exit
bound: stopping starts at the limit plus 30 seconds. At that point BenchBox cancels remote work (only if the cleanup
had not already started at the limit), writes the partial result, ends the child processes it started and exits with
code 124. That takes a few seconds, within 5 seconds when the remote cleanup had started at the limit; it takes up to 25
seconds longer only if the cleanup had not started. A cleanup that has not finished by then is reported as
`Remote cleanup did not finish within 25 seconds`. A failed cleanup does not change the exit code (124) or the
`timed_out` result. Its error is printed to standard error as `Remote cleanup failed: ...` on the command line, also
in a quiet run, logged as a warning by MCP runs and by `adapter.run_benchmark(timeout_seconds=...)`, and recorded in
`validation_details["timeout"]["cleanup_errors"]` of the timed-out result. A resource whose stop failed stays marked
as started, so the normal close of the adapter tries again.

The warning is shown on every surface that takes a limit: the command line (once per run, from the platform the run
uses, including a platform chosen interactively), the `warnings` list of the MCP `run_benchmark` and `start_benchmark`
results, and a log warning from `adapter.run_benchmark(timeout_seconds=...)` in Python.

From Python, `adapter.run_benchmark(timeout_seconds=...)` and `benchmark.generate_data(timeout_seconds=...)` raise
`RunTimeoutError` when the limit is reached. Import it from the public module:

```python
from benchbox.core.exceptions import RunTimeoutError
```

The error carries `timeout_seconds`, `phase`, `query_id` and `detail`. It derives from `Exception`, not `BenchBoxError`.

| Platform | Cancel a statement | Stop a job, session or cluster | Run-started work is known | Implemented |
|---|---|---|---|---|
| Onehouse Quanton | Job cancel API | Terminate a cluster the client provisioned | Job ids the client submitted | Yes |
| BigQuery | Query job cancel | None in the query client | Job per query run through `execute_query`; load and DDL jobs are not tracked | Yes |
| EMR Serverless | Job run cancel | Stop an application the run created | Job run ids; created-by-run flag | Yes |
| AWS Glue | Stop job runs | None used | Job run ids | Yes |
| Dataproc | Job cancel | Delete an ephemeral cluster the run created | Job ids; created-by-run flag | Yes |
| Dataproc Serverless | Cancel the batch's create operation | None | Batch id and operation handle at submission | Yes |
| Athena | Cursor cancel (stop query execution) | None | Cursor registered before `execute`, in `execute_query` only; load and DDL statements are not tracked; query id read from it at cancel, and a cancel before the service returned one is reported as failed | Yes |
| Athena Spark | Stop calculation execution | Terminate the session the run started | Calculation ids at submission; the adapter only ever uses a session it started | Yes |
| Databricks (SQL) | Cursor cancel | None; the warehouse is never stopped | Cursor registered before `execute`, in `execute_query` only; load and DDL statements are not tracked; a cancel before the service returned a query id is reported as failed | Yes |
| Databricks DataFrame, Snowpark Connect | Session interrupt needs tags the adapter does not set | Session stop | No | No |
| Snowflake | Abort by query id | None | No: the connector sets the query id only after the statement returns, so nothing is known while it runs | No |
| Redshift | None on the connector path | Cluster stop (never ours) | Query id after the call | No |
| Starburst | Cursor cancel (Trino client) | None | Cursor registered before `execute`, in the query path only; load and DDL statements are not tracked; a cancel before the service returned a query id is reported as failed | Yes |
| Synapse, Fabric Warehouse, Fabric Lakehouse | ODBC `SQLCancel` through the cursor | None | Cursor registered before `execute`, in `execute_query` only; load and DDL statements are not tracked | Yes |
| Fabric Spark, Synapse Spark | Statement cancel over Livy | Delete a session the run created, including one still starting up | Statement ids at submission; created-by-run flag set when the create call returns the session id | Yes |
| ClickHouse Cloud | Server `KILL QUERY` | None | Query ids generated by the run | No: `KILL QUERY` acts on one replica, and which replica runs a statement is not known; a finished statement can make it raise `NOTHING_TO_KILL`; the HTTP client cannot run it on the busy connection, so a second connection would be needed; none of this can be checked without a live service |
| Firebolt, Databend, MotherDuck | Not retained or no ids | None | No | No |

GizmoSQL is not a registry `cloud` platform; it already cancels a running statement at the limit.
