<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

```text
█                   █    █
█▀▀▄ █▀▀█ █▀▀▄ █▀▀▀ █▀▀▄ █▀▀▄ ▄▀▀▄ ▀▄▄▀
█▄▄▀ █▄▄▄ █  █ █▄▄▄ █  █ █▄▄▀ ▀▄▄▀ ▄▀▀▄
```

# BenchBox

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Beta Software](https://img.shields.io/badge/Status-Beta-blue.svg)](https://github.com/BenchBox-dev/benchbox/issues)
[![codecov](https://codecov.io/github/BenchBox-dev/BenchBox/graph/badge.svg?token=3NY6DK7MDO)](https://codecov.io/github/BenchBox-dev/BenchBox)
[![PyPI Release](https://img.shields.io/pypi/v/benchbox)](https://pypi.org/project/benchbox/)
[![PyPI Downloads](https://img.shields.io/pepy/dt/benchbox.svg?label=PyPI%20Downloads)](https://pypi.org/project/benchbox/)

BenchBox is an open-source Python toolkit for benchmarking analytical data
platforms. It generates and loads data, runs repeatable workloads, validates
execution, and records [comparable results](https://benchbox.dev/docs/concepts/benchmark-methodology.html#when-two-results-are-comparable)
through one workflow.

Use BenchBox to evaluate local databases, cloud data warehouses, and DataFrame
runtimes with the same benchmark definitions. It is built for data engineers,
platform evaluators, and performance practitioners who need evidence they can
inspect and reproduce.

BenchBox focuses on online analytical processing (OLAP). If you need an
online transaction processing (OLTP) benchmark, see the
[comparison of database benchmarking tools](https://benchbox.dev/docs/concepts/benchmarking-tools-compared.html).

## Why BenchBox?

- **Run recognized workloads.** Use TPC-H, TPC-DS, TPC-DI, ClickBench, SSB,
  Join Order Benchmark, and BenchBox's focused primitive workloads.
- **Compare different kinds of engines.** Run the same benchmark against SQL
  databases, cloud warehouses, and native DataFrame APIs.
- **Control the full run.** Generate data, create schemas, load tables, execute
  queries, validate results, and capture metrics from one command.
- **Reproduce results.** Record the benchmark, scale, platform, configuration,
  tuning, environment, timings, and validation evidence in structured result
  bundles.
- **Inspect before you spend.** Preview planned queries, files, phases, and
  configuration with dry-run support.
- **Analyze and share evidence.** Compare runs, render terminal charts, export
  reports, and contribute results to the public Results Explorer.

## Quick Start

The quickest local path uses DuckDB and a small TPC-H dataset.

### 1. Install BenchBox with DuckDB

Using [uv](https://docs.astral.sh/uv/):

```bash
uv add benchbox --extra duckdb
```

Using pip:

```bash
python -m pip install "benchbox[duckdb]"
```

DuckDB is an optional dependency. A plain `benchbox` installation includes
SQLite but does not include DuckDB.

The commands below use the `benchbox` executable installed by either method.
If you used `uv add` and have not activated the project environment, prefix
each command with `uv run --`.

### 2. Run a benchmark

```bash
benchbox run \
  --platform duckdb \
  --benchmark tpch \
  --scale 0.01
```

This command generates about 10 MB of TPC-H data, loads it into DuckDB, runs
the benchmark, validates the execution, and stores the result under
`benchmark_runs/`.

### 3. Inspect the result

```bash
benchbox results
```

The summary lists each recent run's benchmark, platform, timestamp, duration,
query count, and BenchBox version.

To preview a run without executing it:

```bash
benchbox run \
  --dry-run ./preview \
  --platform duckdb \
  --benchmark tpch \
  --scale 0.01
```

### DuckDB versions and database files

BenchBox supports DuckDB 1.x and 2.x. DuckDB 2.x writes new database files in a
storage format that DuckDB 1.x cannot open: a 1.x process reports
`Trying to read a database file with version number 999`. Running BenchBox on
DuckDB 2.x therefore makes these files unreadable by DuckDB 1.x:

- the `.duckdb` database (and its `.wal` file) that a DuckDB run creates, including
  databases BenchBox reuses between runs when 2.x creates them;
- DuckLake catalogs (`metadata.ducklake`) created by the DuckLake platform and the
  DuckLake format converter;
- the DataFrame SQL-parity database `_write_primitives_df_parity.duckdb` that the
  write-primitives benchmark leaves in its data directory.

A file that DuckDB 1.x created stays readable by 1.x after DuckDB 2.x opens and
writes it. Result JSON files, the SQLite results store, generated Parquet and
CSV data, and the Results Explorer snapshot (written in the DuckDB 1.0 storage
format) are not affected. To hand a database to someone on DuckDB 1.x, run it
with a 1.x `driver_version` or export it with `EXPORT DATABASE` and import the
export there.

Continue with the [five-minute guide](https://benchbox.dev/docs/usage/getting-started.html), or see
the [installation guide](https://benchbox.dev/docs/usage/installation.html) for other platforms and
package extras.

## What can you benchmark?

### Benchmarks

BenchBox includes several kinds of analytical workloads:

- **TPC standards:** TPC-H, TPC-DS, and TPC-DI
- **Academic benchmarks:** SSB, AMPLab, and Join Order Benchmark
- **Industry and real-world workloads:** ClickBench, H2O DB Benchmark, NYC
  Taxi, Flight Data, TSBS DevOps, and CoffeeShop
- **Focused primitives:** read, write, transaction, metadata, and AI operations
- **AI and machine learning:** Vector Search
- **Semi-structured data:** [Parquet VARIANT, JSON and nested columns](#semi-structured-data-experimental)
- **Experimental variants:** TPC-DS One Big Table, TPC-Havoc, TPC-H Skew, and
  TPC-H Data Vault

See the [benchmark catalog](https://benchbox.dev/docs/benchmarks/index.html) for workload details,
resource guidance, and selection help.

### Semi-structured data (experimental)

This benchmark follows Ramona C. Truta's study
[Measuring Parquet Variant Across DataFusion and DuckDB](https://ramonactruta.substack.com/p/measuring-parquet-variant-across),
measured with her [sqlbenchdag](https://github.com/rctruta/sql-benchmarks-dagster)
harness (Apache-2.0). Its shredding layouts, codec and row-group sweeps, write
measurements, external-versus-native DuckDB comparison and same-bytes,
same-answers fairness controls come from that work. The events and queries are
BenchBox's own; their envelope keys mirror the Bluesky events she measured.
The [Semi-Structured benchmark guide](https://benchbox.dev/docs/benchmarks/semi-structured.html)
walks through layout and cross-engine comparisons and troubleshooting, and
`examples/getting_started/local/duckdb_semi_structured.py` and
`duckdb_semi_structured_layouts.py` run the smoke test and a layout comparison.

Use DuckDB 2.x for the controlled Parquet writer. This smoke run generates
10,000 synthetic events and scans their files directly. Use a fresh database
for each run, not a database from a previous layout.
DuckDB 1.5 cannot reliably disable automatic shredding, so it cannot write
`unshredded` or `mixed` or run the write suite. On 1.5, SS16 inspects
the projected payload as JSON to distinguish missing keys from explicit nulls.

```bash
benchbox run --platform duckdb --benchmark semi_structured --scale 0.01 \
  --phases generate,load,power --table-mode external \
  --benchmark-option layout=envelope --seed 42 --non-interactive
```

Use `--table-mode native` to import the same files and checkpoint before
querying. External setup counts rows, so neither path measures cold storage.
Use `--queries SS09,SS10` for the paired promoted and residual filters.
The `benchmark.semi_structured` block in the result records the files, writer, physical
paths, storage mode, thread count, validation and setup costs. Native segment
metadata is separate: a shredded source does not imply shredded native storage.

- **Standard:** scale 1 generates one million events. Keep the seed, domain,
  threads, cache policy and query repetitions fixed across comparisons.
- **Shredding:** change `--benchmark-option layout=...` to `unshredded`,
  `envelope`, `deep` (also promotes sparse text and a nested code), or `mixed`
  (unshredded and deep shards). The controls are `json` (text) and `struct`
  (typed nested columns). STRUCT omits mixed-type, missing/null and full
  document queries because its conversion loses information.
- **Storage:** repeat `--benchmark-option` for `codec=zstd` (`snappy` and
  `uncompressed` also work), `row_group_size=65536` or `clustered=true`.
  Compare 16,384 through 1,048,576 rows per group and check actual groups.
- **Evolution and research:** use `evolution=true` to add fields halfway
  through the stream. Vary `drift`, `sparsity` (text presence probability),
  `selectivity`, `depth`, `vocabulary` or `kinds` one at a time.
  `profile=read`, `write`, `telemetry`, `clickstream`, `metadata` or `ai`
  adds domain fields and SS21. No existing benchmark or TPC score changes.

`fixed_mix_seconds` sums one measured median for each of SS01–SS20.
SS17 serializes whole documents. SS18 enumerates dynamic keys and sums
values by converting only the attributes object to JSON on the VARIANT path.
Missing, failed, unvalidated or duplicated measurements give no score.
SS21 and warm-ups do not count. Use
`benchbox.core.semi_structured.report.build_comparison_report(baseline, candidate)`
on two exported JSON dictionaries for matched ratios and native ingest
payback. Do not interpret the smoke run as a speed ranking.

```python
from benchbox import SemiStructured

workload = SemiStructured(layout="mixed", events={"profile": "write", "seed": 42})
files = workload.generate_data()
write_metrics = workload.run_writes()
```

`run_writes()` uses temporary targets for parse, serialization, shredding,
re-shredding, native import, append, layout rewrite and nested update. It
reopens outputs for verification. Amplification is output file size divided
by input size, not device I/O. Memory samples are not peak usage.

`workload.read_external("spark", threads=2)` uses local PySpark 4 with a
compatible JDK. For `workload.read_external("datafusion", threads=2)`, build
the optional in-process reader from this checkout with Rust 1.95 or later:
`uv pip install ./bindings/datafusion_variant`. Stock DataFusion is unchanged.
The reader is built on
[datafusion-variant](https://github.com/datafusion-contrib/datafusion-variant)
(Apache-2.0).
Both readers run SS01–SS20 on the original files through one canonical
`variant_get` query set and check every answer against the independent oracle.
Tested with PySpark 4.2.0 and DataFusion 56.0.0 (`datafusion-variant` 56.0.0):
Spark validates all 20 queries on the unshredded, envelope, deep and mixed
layouts; DataFusion validates all 20 on the single-file unshredded, envelope and
deep layouts. The recorded DataFusion gap is the mixed layout: the binding
cannot combine Variant columns from files with different physical shredding, so
`read_external("datafusion")` raises a `ValueError` naming the gap on that
layout. Runs that skip only some queries list them in `unsupported_queries`.
An engine that validates all 20 gets a fixed-mix score. Like DuckDB's external
setup, each reader counts the events once before timing queries, times each
query through fetching its rows, and runs the runner's default one warm-up and
three measured iterations (`warmup_iterations=` and `iterations=` change them).
A DuckDB `--table-mode external` run on the same files with the same thread
count and iteration settings compares with it on the platform axis.
A missing engine or unsupported query is an error, not a fallback to JSON or a
different engine.

For offline checks, `compile_document_sql` in
`benchbox.core.semi_structured.documents` generates SQL for Snowflake,
Databricks Delta, Spark Delta or Iceberg v3, Doris, ClickHouse JSON,
PostgreSQL JSONB, Redshift SUPER and BigQuery JSON, reading and parsing the
document column natively on each. The last four are document comparisons,
not Parquet VARIANT readers. Only call
`workload.run_documents(adapter, connection, enabled=True, table="new_events")`
on a provisioned test connection with permission to create a new table.
Pass `table_format="delta"` or `"iceberg"` for Spark. Execution can incur
charges and leaves the table for inspection. A failed PostgreSQL load rolls
back and leaves no table; on the other platforms a partial load remains.
SQL generation alone does not establish runtime support.

### TPC-DI

TPC-DI measures data integration. A run loads a warehouse from source files,
applies two incremental updates, and then checks the warehouse with the
specification's audit.

BenchBox's TPC-DI ETL is based on Shannon Barrow's
[databricks-tpc-di](https://github.com/shannon-barrow/databricks-tpc-di) (MIT).
Mimoune Djouallah's DuckDB implementation,
[djouallah/tpcdi](https://github.com/djouallah/tpcdi) (MIT), was the reference
for adapting that SQL to DuckDB, and BenchBox compares its DuckDB results with
it. The audit SQL from the specification's appendices is the copy shared by
[abroniewski/TPC-DI-MS-SQL-Benchmark](https://github.com/abroniewski/TPC-DI-MS-SQL-Benchmark).

Every TPC-DI result carries this label: "Derived from TPC-DI. Not an audited TPC
result; not comparable to TPC Benchmark Results."

- **Platform and status.** TPC-DI is in beta. It runs in SQL mode on DuckDB,
  DataFusion, ClickHouse Local (chDB), ClickHouse server, PostgreSQL, CedarDB, StarRocks, Doris, Databend, DuckLake, Hardcharger, GizmoSQL, Trino, PySpark and Velox (Gluten on Spark), and in DataFrame mode on Polars
  (`--platform polars-df`), DataFusion 55.0.0 (`--platform datafusion-df`),
  pandas 3.0.5 (`--platform pandas-df`), Dask 2026.8.0 (`--platform dask-df`)
  and PySpark 4.2.0 (`--platform pyspark-df`, which needs Java 17 or 21). A
  DataFrame run implements the ETL in the engine's DataFrame API, writes the
  warehouse to Delta Lake at each commit point inside the timed phases, and runs
  the unmodified audit in DuckDB over the Delta tables (audit engine
  `duckdb-export`, untimed). It needs the `deltalake` and `duckdb` packages.
  Each phase's validation query also runs in DuckDB, inside the timed phase, so
  a DataFrame run's times include that DuckDB work.
- **Tested versions and scale.** The largest scale factor at which each mode
  passed all 258 audit checks with all 20 warehouse tables equal to DuckDB's, on
  a 16 GB Linux host. BenchBox warns, and still runs, above that scale. No
  larger scale has passed this check. A newer engine version than
  the one listed runs without a notice and has not been tested.

  | Engine and mode | Selector | Tested version | Largest scale factor passed |
  |---|---|---|---|
  | DuckDB, SQL | `duckdb` | 2.0.1 | 10 |
  | DataFusion, SQL | `datafusion` | 55.0.0 | 10 |
  | ClickHouse Local, SQL | `clickhouse-local` | 4.5.0 | 10 |
  | ClickHouse server, SQL | `clickhouse-server` | 26.11 | 5 |
  | DuckLake, SQL (DuckDB runs the SQL) | `ducklake` | 2.0.1 | 5 |
  | Hardcharger, SQL (DuckDB runs the SQL) | `hardcharger` | 2.15.1 | 5 |
  | GizmoSQL, SQL (DuckDB runs the SQL) | `gizmosql` | 1.42.5 | 5 |
  | Polars, DataFrame | `polars-df` | 2.1.0 | 10 |
  | DataFusion, DataFrame | `datafusion-df` | 55.0.0 | 5 |
  | pandas, DataFrame | `pandas-df` | 3.0.5 | 5 |
  | Dask, DataFrame | `dask-df` | 2026.8.0 | 5 |
  | PostgreSQL, SQL | `postgresql` | 18.6 | 3 |
  | CedarDB, SQL | `cedardb` | v2026-12-02 | 3 |
  | StarRocks, SQL | `starrocks` | 4.1.8 | 5 |
  | Doris, SQL | `doris` | 4.0.3 | 5 |
  | Trino, SQL | `trino` | 484 | 5 |
  | PySpark, SQL | `pyspark --mode sql` | 4.2.0 | 5 |
  | Databend, SQL | `databend` | 1.2.925-patch-16 | 5 |
  | Velox (Gluten on Spark), SQL | `velox:remote` | 1.8.0 | 3 |
  | PySpark, DataFrame | `pyspark-df` | 4.2.0 | 3 |

  On Dask each step's output is collected into one frame for the Delta commit,
  so the largest table must fit in memory on the client. Dask's incremental
  updates are far slower than DuckDB's: about 136 s each at scale factor 3,
  against about 1 s.

  At scale factor 5 the historical load runs out of CedarDB's working memory in the
  8 GiB container, and BenchBox's memory check refuses PySpark in
  DataFrame mode, which it estimates to need 18 GB.
  The ClickHouse Local version is the chDB package version. DataFusion,
  Polars, pandas, Dask and PySpark DataFrame mode keep the warehouse in memory,
  so durability (clause 3.4.6) is not claimed for them.
- **Trino settings.** Trino needs three things: an Iceberg catalog for the
  warehouse (`--platform-option catalog=iceberg`), a Hive catalog through which
  the staging files are read (`--platform-option source_catalog=hive`), and the
  BenchBox data directory mounted into the server at the same path as on the
  client. It runs the audit's checks as separate statements.
- **Velox (Gluten on Spark).** The tested version is Gluten's, on Spark 4.0.2 with
  Delta Lake 4.4.1. Velox runs part of each query and Spark runs the
  rest. Each result records the share of operators Velox ran, for the ETL
  (everything the server ran up to the audit, including the visibility queries)
  and for the audit, in `platform.execution_engine.observed_native_share`. The share is
  read from the server's Spark UI while the run proceeds, on port 4040 or the one
  in `SPARK_UI_PORT`; when the UI cannot be read the result says so and records
  no share. `table_scans` compares native Delta scans with Spark Parquet scans.
  The record gives both counts separately for ETL and audit. At least 90% of
  scans must be native during ETL and across both phases combined.
  The run prints the operators Spark handled in each
  phase. Run it against a Spark Connect server, for example the one
  in `docker/velox/` with `docker-compose.tpcdi.yml` over `docker-compose.yml`,
  with `--platform velox:remote --platform-option table_format=delta`.
- **PySpark SQL settings.** Run it with `--platform pyspark --mode sql
  --platform-option table_format=delta` on Java 17 or 21, with the Delta Lake jar on
  Spark's classpath, for example `PYSPARK_SUBMIT_ARGS="--packages
  io.delta:delta-spark_4.2_2.13:4.5.0 pyspark-shell"`. It is tested with Delta
  Lake 4.5.0. Other table formats are refused. A fault in Spark 4.2.0 can lose a
  cached block while a step publishes its tables. Local task retries can
  recover the read (see [Platforms](#platforms)). If the query still fails,
  the run is invalid.
- **No Java.** TPC-DI source data is generated by `benchbox-datagen`, which
  installs with BenchBox and needs no Java and no download from the TPC. Its
  staging data files match DIGen byte for byte at scale factors 3 and 5. BenchBox
  does not run the TPC's DIGen and PDGF, and `--datagen-backend legacy` is
  refused for TPC-DI. Stored
  results that name the `digen` provider keep their provider, tools hash and
  report evidence.
- **No table tuning.** TPC-DI warehouse tables cannot be sorted, partitioned
  or clustered.
- **Input layouts.** `--file-layout` can sort, Z-order cluster or split the TPC-DI
  source files: `sort=TABLE.COLUMN`, `cluster=TABLE.COLUMN` (two or more
  columns) and `parts=N`, for `Trade`, `TradeHistory`, `CashTransaction`,
  `HoldingHistory`, `WatchHistory` and `DailyMarket`. `parts=N` also splits
  `CustomerMgmt.xml` and the FINWIRE records. Sorting and clustering apply to
  all three batches; splitting applies to the historical batch. Layouts, and the
  input formats below, are offered on DuckDB, DataFusion, ClickHouse Local,
  Polars and pandas. Other engines, PostgreSQL, CedarDB and StarRocks included,
  refuse them.

  ```bash
  benchbox run --platform datafusion --benchmark tpcdi --scale 3 --phases generate,load,power --file-layout cluster=WatchHistory.w_c_id,cluster=WatchHistory.w_s_symb,parts=4
  ```

  From Python, pass the same settings as `data_organization=`, for example
  `{"table_configs": {"Trade": [{"name": "t_dts"}]}, "parts": 4}`. The load phase writes a
  copy in a `source/layout-*` directory of its own before the timed load and
  removes it when the run ends; the generated files stay unchanged and still
  supply row counts, the audit and the answer key. Give the layout to the command
  that runs the load or power phase. A killed run can leave its `source/layout-*`
  directory behind; delete it when no run is active. A layout makes the run
  non-standard: the result records it, has no `tpc_di_rps`, reports
  `not_validated`, and is never published or ranked. It usually changes load
  time little. Partitioning, Hilbert clustering, warehouse tables such as
  `DimTrade`, and sorting XML, FINWIRE, CSV or reference files are refused, as
  are `--presort`, gzip, a compression level and a `--table-format` of `vortex`,
  `delta` or `iceberg`.
- **Input formats.** `--table-format parquet` loads the six large pipe files as
  Parquet (`parquet:zstd`, `parquet:snappy` or `parquet:none` picks the codec), and
  `--compression zstd` loads them as Zstandard text. Both work with
  `--file-layout`, and both make the run non-standard.
  From Python, pass `data_organization={"output_format": "parquet"}` (`zstd` unless
  `compression` says otherwise) or `{"compression": "zstd"}`. A
  `DataOrganizationConfig` object must name its `output_format`. The load phase converts the files, so `benchbox
  datagen` refuses both options for TPC-DI. Expect little change: at scale 0.1 the historical
  load took 1.17 s from text, 1.13 s from Parquet and 1.18 s from Zstandard on
  DuckDB, and 2.05, 1.97 and 2.03 s on ClickHouse Local (medians of three
  interleaved runs on one Mac).
- **Scale factors.** 3, 5, 10 and 100 are the standard scale factors; 5 is the
  default. 0.01, 0.1 and 1 are test scales: BenchBox derives them from the
  native scale factor 3 output by a seeded, deterministic downsample. For each
  batch it picks securities in seeded order until the proportional trade budget
  is met (securities with cancelled, commission or fee trades first), samples
  trades inside them, and keeps every daily market row of the securities the kept
  trades and watch pairs reach. Watch pairs are sampled the same way and cash
  transactions by account, each under its own per-batch budget proportional to
  the scale. It keeps every foreign key closed, the audit's rare cases and, only
  where the sample still lacks them, customers for enough local tax rates to
  reach 301, so the full audit still passes. The staging manifest records
  target, sampled and kept counts for trades, cash transactions and watch pairs,
  and the forced counts for trades. Test-scale data is not
  conformant to any TPC-DI scale factor. A test-scale result
  carries the label "Subscale" (compliance class `unofficial_subscale`), ranks
  only in the subscale lane and is never published. The staging manifest records
  the source provider and version, the digest of the scale factor 3 data files,
  the seed, the target scale and the sampler version, and its
  `Generator_audit.csv` states the source generator's parameters at scale
  factor 3. The sample's identity does not depend on the native library
  version. Scales between 0 and 3 other than the test scales are refused.
  Other scales are
  non-standard, including non-whole scales such as 3.5 supplied in a result
  bundle. They carry the label "Non-standard scale: compared only at the same
  scale" and are never ranked. BenchBox applies no scale floor in validation,
  publication or ranking. Generation still uses the producer's supported range:
  0.01, 0.1, 1 and whole-number scales of 3 or more.
- **One command.** TPC-DI times the historical load from the end of
  initialization, and a `power` run always initializes the warehouse again, even
  on an existing database. Run the phases together:

  ```bash
  benchbox run --platform duckdb --benchmark tpcdi --scale 0.01 --phases generate,load,power
  ```

  For DataFusion or ClickHouse Local, replace `--platform duckdb` with
  `--platform datafusion` or `--platform clickhouse-local`. For PostgreSQL, use `--platform postgresql` with its
  connection options, for example `--platform-option username=benchbox
  --platform-option password=benchbox`. It is tested on PostgreSQL 18.
  At scale 3 and above PostgreSQL needs more shared memory than Docker's 64 MB
  default: start your own container with `--shm-size=1g`. The bundled
  `docker/postgresql/docker-compose.yml` already sets it.
  CedarDB takes the same kind of options with `--platform cedardb`; TPC-DI has run
  on CedarDB v2026-12-02 only. For StarRocks, use `--platform starrocks` with
  `--platform-option port=19030 --platform-option http_port=18040` for the
  bundled `docker/starrocks/docker-compose.yml`; TPC-DI has run on StarRocks
  4.1.8 only. **StarRocks reader limitation:** During an append to
  `FactMarketHistory`, one query returned the new row count but the old maximum
  batch ID. We reproduced this [inconsistent read](https://github.com/StarRocks/starrocks/issues/88425)
  outside BenchBox. The existing score remains ranked, but a correct final
  warehouse does not guarantee consistent reads during updates.
  For Apache Doris, use `--platform doris` with, for the bundled
  `docker/doris/docker-compose.yml`, `--platform-option port=19031
  --platform-option http_port=18030 --platform-option be_http_port=18040`; TPC-DI
  has run on Doris 4.0.3 only. **Doris reader limitation:** During `INSERT
  OVERWRITE`, a concurrent query can rarely fail with error 1105 (`errCode = 2`
  with no detail). The failed query returned no rows. We observed no incorrect
  results. BenchBox treats the read as a failure, not as an empty table.
  For a Databend server you run yourself, use
  `--platform databend:self-hosted` with `--platform-option host=...` and its
  user and password (add `--platform-option ssl=false` for plain HTTP). A server
  on `localhost` is recorded as self-hosted without the suffix. Set
  `BENCHBOX_ACKNOWLEDGE_BILLABLE_PLATFORM=1`, which BenchBox asks of every
  Databend run. TPC-DI needs version 1.2.925-patch-16 or newer and refuses an
  older server, which can silently drop rows from some joins;
  `docker compose -f docker/databend/docker-compose.yml up -d` starts it.
  For a ClickHouse server, use `--platform clickhouse:server` with
  `--platform-option password=...`. TPC-DI needs version 26.11 or newer and
  refuses an older server before loading anything;
  `docker compose -f docker/clickhouse/docker-compose.yml -f
  docker/clickhouse/docker-compose.tpcdi.yml up -d` starts 26.11. BenchBox streams
  the source files to the server over its HTTP port.
  DuckLake is a table format on DuckDB: with `--platform ducklake`, DuckDB runs
  every TPC-DI statement and DuckLake stores and commits the tables. Do not read
  a DuckLake result as a second SQL engine.
  Hardcharger is a DuckDB server: with `--platform hardcharger`, its DuckDB
  engine runs every TPC-DI statement on the server, so do not read the result as
  a second SQL engine. The server reads the generated source files by path, so it
  must see the benchmark's data directory.
  GizmoSQL (`--platform gizmosql`) is DuckDB served over Arrow Flight SQL, with
  the same requirement: DuckDB runs the SQL, and the server must see the data
  directory.

  TPC-DI runs once per invocation. `--iterations` above 1, warm-up runs, other
  phases and `--official` are refused.
- **XML input.** During the timed historical load, every engine reads
  `CustomerMgmt.xml` with BenchBox's XML reader, which needs no DuckDB extension.
  DataFrame runs still install and load DuckDB's `delta` extension.
- **Result.** A TPC-DI run writes result schema 2.14 or later. The `benchmark.tpcdi` block
  records the source, timing, audit, visibility and validity evidence, including
  separate hashes for the original audit SQL and the statements the engine ran.
  `summary.tpc_metrics` holds `th`, `ti1`, `ti2` and `tpc_di_rps`. The timed rows
  are `TDI_HISTORICAL`, `TDI_INCREMENTAL_1` and `TDI_INCREMENTAL_2`. The metric
  is absent when the audit fails or the run is not valid: an incremental update
  over 3600 s, or a late visibility query, makes the run not valid.
- **Rankings.** `benchbox report rankings` never ranks TPC-DI. The Results
  Explorer ranks by TPC_DI_RPS at the standard scale factors 3, 5, 10 and 100.
- **Publication evidence.** BenchBox checks that the bundle agrees with itself
  and that its source evidence (report hash and row counts) matches a measured
  reference: for `benchbox-datagen` at 3, 5, 10 and 100, and for stored DIGen bundles at 3 and 5.
  A stored DIGen bundle at 10 or 100 has no reference and rests on internal consistency.
  Neither check attests that the run happened as recorded. The evidence is
  self-reported both where it matches a reference and where no reference exists.
  Publishing a result needs a full audit pass, a valid run and the owner's approval.

### Platforms

BenchBox uses adapters to run workloads across three broad groups:

- local and embedded SQL engines, such as DuckDB, SQLite, and DataFusion;
- cloud warehouses and distributed SQL engines, such as Snowflake, BigQuery,
  Databricks, Redshift, ClickHouse, Spark, Trino, and PrestoDB; and
- native DataFrame runtimes, such as Polars, Pandas, PySpark, DataFusion,
  Dask, and cuDF.

For TPC-H, TPC-DS and other benchmarks with DECIMAL columns, use DuckDB
instead of SQLite or cuDF. Both refuse these runs before generating data.
QuestDB stores money as DECIMAL; reload older tables and start a new baseline.

Support status and published evidence answer different questions. A supported
adapter can be available before the public results corpus contains a run for
that platform. Check the [platform guides](https://benchbox.dev/docs/platforms/index.html),
[platform comparison matrix](https://benchbox.dev/docs/platforms/comparison-matrix.html), and
[public support contract](https://benchbox.dev/docs/reference/public-contracts.html) before planning
a comparison.

**Local PySpark runs allow up to four attempts per task.** When BenchBox starts Spark
on the local machine it uses `local[*,4]`, or `local[N,4]` when a thread count
is set, in place of Spark's single attempt. This works around a fault in Spark
4.2.0 in which reading a cached block while it is being dropped fails with
`Block ... does not exist`. The fault was shown on plain Spark and has not been
reproduced with Delta Lake. BenchBox warns about failed task attempts and
records their count in `execution.failed_task_attempts`. This run-wide count
includes setup work and failures that Spark did not retry. Only attempts
within timed phases contribute to those times. Zero means no failures were
observed, `not_captured` means the count was unavailable, and an absent field
means no count was recorded. Code that builds a Spark or PySpark adapter can
pass `master` to choose another value; `benchbox run` has no option for it.

<!-- benchbox-registry-counts:start -->

- Platform registry: **54** metadata entries; **50** SQL-capable; **18** DataFrame-capable; **14** dual-mode; support status counts: stable=5, beta=29, experimental=19, deprecated=1.
- Benchmark registry: **24** metadata entries; **23** public discovery entries.

<!-- benchbox-registry-counts:end -->

These counts come from BenchBox's registries and are checked in the test suite.
Use `benchbox platforms list` and `benchbox benchmarks list` for the current
names and support details.

## Results you can inspect and compare

Each run records more than a headline time. Result bundles can include query
timings, validation status, resource measurements, platform configuration,
tuning evidence, environment metadata, cost data, and captured query plans.
The available fields depend on the platform and run configuration.

Use the CLI to inspect, visualize, and export local results:

```bash
uv run -- benchbox results
uv run -- benchbox visualize benchmark_runs/results/*.json
uv run -- benchbox export --last --format html
```

The public [BenchBox Results Explorer](https://benchbox.dev/results/) lets you
inspect published runs and their provenance. Comparisons are meaningful only
when the workload, scale, phase, configuration, tuning, hardware, and evidence
are compatible; a shared benchmark name alone is not enough.

To contribute a complete run, follow the
[result contribution guide](https://benchbox.dev/docs/contributing-results.html). It explains local
validation, privacy safeguards, trust labels, and how to submit a pull request
against `develop`.

## Learn more

| Goal | Start here |
| --- | --- |
| Install BenchBox | [Installation and environment setup](https://benchbox.dev/docs/usage/installation.html) |
| Run your first benchmark | [Getting started in five minutes](https://benchbox.dev/docs/usage/getting-started.html) |
| Learn the CLI | [CLI quick reference](https://benchbox.dev/docs/usage/cli-quick-start.html) |
| Choose a benchmark | [Benchmark catalog](https://benchbox.dev/docs/benchmarks/index.html) |
| Choose a platform | [Platform selection guide](https://benchbox.dev/docs/platforms/platform-selection-guide.html) |
| Use a DataFrame runtime | [DataFrame platforms](https://benchbox.dev/docs/platforms/dataframe.html) |
| Use the Python API | [Python API reference](https://benchbox.dev/docs/reference/python-api/index.html) |
| Find examples | [Examples guide](https://benchbox.dev/docs/usage/examples.html) |
| Troubleshoot a run | [Troubleshooting guide](https://benchbox.dev/docs/usage/troubleshooting.html) |
| Understand the design | [Architecture overview](https://benchbox.dev/docs/concepts/architecture.html) |
| Add a platform | [Adding new platforms](https://benchbox.dev/docs/development/adding-new-platforms.html) |
| Create a custom benchmark | [Custom benchmark guide](https://benchbox.dev/docs/advanced/custom-benchmarks.html) |

The [documentation index](docs/README.md) links to the complete user,
reference, design, and contributor documentation.

## Installation and platform setup

The quick start intentionally installs only the DuckDB extra. BenchBox offers
separate extras for cloud services, database drivers, DataFrame libraries, and
development tools so that you install only what you need.

See the [installation guide](https://benchbox.dev/docs/usage/installation.html) for the supported
package managers and extras. Then use the dependency checker for your target
platform:

```bash
uv run -- benchbox check-deps --platform databricks
```

Platform guides cover credentials, connection settings, and platform-specific
options. Do not put credentials in configuration files that you commit.

### Saved platform credentials

`benchbox setup --platform <name>` saves credentials to `~/.benchbox/credentials.yaml`. The file is
**not encrypted**: Snowflake, Redshift, SingleStore and Athena secrets, AWS keys and the Databricks token are
stored as plain YAML text. BenchBox creates `~/.benchbox` with mode `0700` and the file with mode `0600`, and
tightens a wider existing file on the next write with a warning, but any process you run can still read it.

To keep a secret out of the file, write an environment reference as the value instead:

```yaml
snowflake:
  account: myorg-myaccount
  username: benchmark_user
  password: ${SNOWFLAKE_PASSWORD}
```

The reference is expanded from the environment each time the file is read, and is kept as written when
BenchBox saves the file again. `benchbox run` reads Snowflake settings only from this file and ignores
`SNOWFLAKE_*` variables on their own; `benchbox setup` can read them for you, and `${VAR}` references are how
`run` picks them up. The hosted-submit token is the one secret stored in the operating system keyring.

## Project status

> **BenchBox is BETA software.** The CLI and core workflows are usable, but
> public APIs may change before 1.0.

Current release: v0.6.1.

Support labels describe the stability of each public surface. The
`benchbox.experimental` namespace has no compatibility guarantee and can change
or be removed without notice. Read the
[public contracts and support taxonomy](https://benchbox.dev/docs/reference/public-contracts.html)
before depending on an experimental or beta interface.

See [PyPI](https://pypi.org/project/benchbox/) for published releases and
[DISCLAIMER.md](DISCLAIMER.md) for project limitations. Release and versioning
details live in the
[backward-compatibility policy](https://benchbox.dev/docs/reference/backward-compatibility.html).

## Contributing

Bug reports, documentation improvements, platform adapters, benchmark work,
and result contributions are welcome.

- Read [CONTRIBUTING.md](CONTRIBUTING.md) before changing the codebase.
- Use [GitHub Issues](https://github.com/BenchBox-dev/benchbox/issues) for bugs
  and feature requests.
- Use [GitHub Discussions](https://github.com/BenchBox-dev/benchbox/discussions)
  for questions and ideas.
- Follow the [result contribution guide](https://benchbox.dev/docs/contributing-results.html) to add a
  benchmark run to the public corpus.

## Disclaimer

BenchBox is an independent open-source project. It is not affiliated with the
Transaction Processing Performance Council or with Joe Harris's past or
present employers. See [DISCLAIMER.md](DISCLAIMER.md) for details.

## License

BenchBox is available under the [MIT License](LICENSE).

The TPC-H and TPC-DS generators (`dbgen`, `qgen`, `dsdgen`, `dsqgen`) and query
templates ship in `benchbox/_binaries/` under the TPC End User License Agreement
(`EULA.txt` beside the templates), with a `NOTICE.txt` for each benchmark. THE TPC
SOFTWARE IS AVAILABLE WITHOUT CHARGE FROM TPC.

The TPC-DI audit, validation and visibility SQL (Appendix A, B and C) ships
unmodified in `benchbox/_binaries/tpc-di/` under the TPC End User License
Agreement (`EULA.txt` beside it), in the wheel and the source distribution. THE
TPC SOFTWARE IS AVAILABLE WITHOUT CHARGE FROM TPC. The SQL comes from a shared
copy, not a TPC download. See [`_sources/README.md`](_sources/README.md) for
its provenance and hashes.

BenchBox does not ship the TPC-DI tools archive (DIGen and PDGF), and no
published release did. The package licence stays MIT.
TPC-DI source data is generated by `benchbox-datagen`, which needs no Java and
reproduces DIGen 1.1.0 (its staging data files match DIGen byte for byte at
scale factors 3 and 5).
