<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Platform Workaround Index

Correct-but-papering-over workarounds in the platform layer: each entry names
the symptom, the workaround, the upstream fix that would allow removal, and
how to verify the upstream fix landed. Sweep this index when an upstream
release notes a matching fix so the workaround does not linger past its need.

## chdb DataFrame fetch SIGABRT on Tuple columns

- **Symptom**: chDB's built-in `format="DataFrame"` SIGABRTs (uncatchable,
  killing the benchmark process) when the result contains a Tuple-typed
  column, for example `read_primitives.array_of_struct` returning
  `Array(Tuple(...))`. The crash also corrupts the on-disk `.chdb` directory
  (`recursive_mutex lock failed`), so later benchmarks fail at session init
  with Code 722 / Code 36 BAD_ARGUMENTS. Observed 2026-04-29 on the
  then-current lock (chdb 4.1.6 / chdb-core 26.1.0, macOS ARM local stress
  run) — the same versions still locked today, so the range includes the
  current lock until the fuller path is re-verified.
- **Workaround**: `ClickHouseLocalClient.execute()` in
  `benchbox/platforms/clickhouse/client.py` fetches `format="ArrowStream"`
  and decodes via pyarrow IPC in `_arrow_to_dataframe` (marked
  `TODO(chdb-tuple-dataframe)`). The DataFrame fetch is a thin wrapper over
  the same Arrow path, so the workaround keeps the perf benefit that replaced
  per-row CSV parsing.
- **Upstream**: [chdb](https://github.com/chdb-io/chdb) issue tracker; the
  `DataFrame` fetch path must survive Tuple-typed columns without aborting.
  Owner: the maintainer files that issue and links the new issue URL from
  the `TODO(chdb-tuple-dataframe)` marker when it exists.
- **Verify**: run the `read_primitives` array-of-struct workload against a
  `format="DataFrame"` fetch on Tuple output; removal is safe when it returns
  rows instead of aborting, with no `.chdb` corruption on repeat runs.
  Narrowing so far (2026-09-26, locked chdb 4.1.6 / chdb-core 26.1.0):
  a bare `Tuple` select, a Decimal-bearing tuple, and the exact
  `array_of_struct` ClickHouse variant shape over small tables all return
  rows via `format="DataFrame"` on macOS ARM, and the reviewer verified the
  catalog query on Linux. The April crash therefore needs the fuller
  benchmark path to reproduce; do not retire the workaround on the minimal
  repro alone.

## ClickHouse DDL via DuckDB dialect plus translate_ddl

- **Symptom**: the ClickHouse schema pipeline asks each benchmark for
  `dialect="duckdb"` and translates it with `translate_ddl` and a ClickHouse
  layout (`Nullable() NOT NULL` handling, `FLOAT[N]` to `Array(Float32)`,
  `DOUBLE[N]` to `Array(Float64)`, ENGINE/ORDER BY injection) in
  `_translate_schema_statement`, instead of consuming ClickHouse-native DDL
  directly.
- **Why not native yet**: `transaction_primitives` and `write_primitives`
  drop their inline PRIMARY KEY under `dialect="clickhouse"` (pk_capability
  rules), and that PK string is what `_extract_primary_key_columns` reads to
  derive ORDER BY. A global dialect swap would silently regress those tables
  to `ORDER BY tuple()`.
- **Decision**: keep the DuckDB-source plus rewrite path. The rewrite set is
  small, covered by schema tests, and explicit. The alternative (teaching PK
  extraction to read benchmark schema metadata, then auditing every
  benchmark's `dialect="clickhouse"` DDL for gaps currently masked by the
  rewrite) is a wider migration: it needs its own TODO with per-benchmark
  ORDER BY regression coverage before the swap. Do not attempt it as a
  drive-by inside unrelated ClickHouse work.
- **Verify**: any future swap must show identical ORDER BY clauses for the
  primitives benchmarks and unchanged schema-test output for all others.

## Read Primitives unit prices

`decimal_arithmetic` divides the extended price by the quantity. In SQL
mode, each engine uses its own division, so the type and precision of the
unit price differ. DataFusion and platforms that run the query in DuckDB,
including pg_duckdb and pg_mooncake, return floating point. pg_duckdb with
`execution_engine=postgres` returns a decimal. ClickHouse returns a decimal
and drops anything below one cent.

In DataFrame mode, except on pandas and Dask, the unit price is
`DECIMAL(38,23)`. Terminating prices,
including half cents, are exact. A recurring price is cut off toward zero
after 23 fractional digits. The query stops if an operand does not fit
`DECIMAL(15,2)` or a terminating price needs more than 23 fractional
digits.

## pandas and Dask DataFrames use floating-point money

- **Symptom**: pandas and Dask DataFrame results hold floating-point amounts.
  The last digits can differ from the exact answer.
- **Reason**: pandas adds exact decimals one value at a time. That made some
  TPC-DS, TPC-Havoc and Read Primitives runs exceed their time or memory
  limits.
- **What BenchBox does**: it converts each decimal to the nearest
  floating-point number when it loads the data. TPC-DS Q67 and Q75 compare
  amounts in whole cents, so that equal amounts stay equal.
- **Not affected**: TPC-DI on pandas and Dask, and every other DataFrame
  engine, keep exact decimals.
- **Comparing results**: these results are labelled as floating point and rank
  apart from exact results.
- **Verify**: remove this entry when pandas and Dask can run the supported
  scale factors with exact decimals.

## Queries that can return floating-point results from exact amounts

- **Symptom**: amounts are stored exactly, but these queries return a
  floating-point result.
- **TPC-DS and TPC-DS OBT Q4 and Q66**: the published text divides each row
  before it adds. DuckDB, DataFusion SQL and QuestDB do that in floating point.
  ClickHouse and CedarDB receive an equal form that adds exact amounts. In
  DataFrame mode, Q4 is floating point. Every engine except pandas and Dask adds
  exact amounts in Q66 and divides once.
- **TPC-DS and TPC-DS OBT Q23**: all totals are exact. Most engines compare them
  with a floating-point threshold (95% of the highest total). DataFusion SQL in
  TPC-DS uses an exact threshold. pandas and Dask are floating point throughout.
- **TPC-DS and TPC-DS OBT Q1, Q6, Q24, Q30, Q32, Q44, Q65, Q81 and Q92, and
  TPC-Havoc `11_v1`**: an amount is compared with a multiple of an average. The
  average is floating point on most engines, so an amount equal to the threshold
  can fall on the wrong side. BenchBox tested the thresholds of Q1, Q6, Q30, Q32,
  Q65, Q81 and Q92 on generated data at scale factor 1, without the queries'
  other filters, and found no wrong row.
- **TPC-H, TPC-H Skew and Data Vault Q22, TPC-Havoc `11_v2` and `22_v1` to
  `22_v10`, and TPC-DS and TPC-DS OBT Q14**: an amount is compared with an
  average. The same tie can occur. These were not tested for it.
- **TPC-DS and TPC-DS OBT Q47, Q53, Q57, Q63 and Q89**: an average is subtracted
  from an exact total. The average is floating point on most engines. QuestDB
  keeps it decimal.
- **TPC-DS and TPC-DS OBT Q58**: three exact totals are averaged, and each total
  is then divided by that average. The average is floating point on DuckDB,
  ClickHouse and QuestDB.
- **NYC Taxi** `passenger-count-analysis`, `cross-fare-comparison`,
  `tip-analysis`, `revenue-by-payment-type`, `hvfhv-base-dispatch-patterns` and
  `hvfhv-driver-pay-analysis`: these average a ratio per trip, which has no exact
  decimal value. The amounts stay exact.
- **Transaction Primitives** `transaction_nested_subquery_updates`: it stores an
  average multiplied by 1.5. With its fixed input the stored value is exact.
- **Write Primitives** approximate price quantile sketches: these are estimates.
- **Reason**: BenchBox keeps each query's published formula. For one engine it
  may send a mathematically equal form, as it does for Q4 and Q66 on ClickHouse
  and CedarDB. TPC-DS Q49 is not affected: it adds exact amounts and divides
  once.
- **Check**: `tests/unit/core/test_money_queries.py` reads the DuckDB plan of
  every catalog query and fails if a query outside this list does the same.
- **Statistics**: Read Primitives `statistical_variance_stddev`,
  `statistical_correlation`, `timeseries_trend_analysis` and
  `statistical_percentiles`, and H2ODB `Q9`, calculate a statistic from exact
  amounts. The statistic may be floating point.

## ClickHouse computes some amount arithmetic in floating point

- **Symptom**: ClickHouse reads a fractional literal as `Float64`, so a money
  amount multiplied by a fractional number is calculated in floating point.
- **Affected queries**: TPC-H, TPC-H Skew and Data Vault Q11 and Q14;
  TPC-Havoc `11_v1`, `11_v2`, `11_v3`, `11_v5`, `11_v6`, `11_v7`, `11_v8`,
  `11_v9`, `11_v10`, `14_v1`, `14_v2`, `14_v3`, `14_v4`, `14_v5`, `14_v6`,
  `14_v7`, `14_v9` and `14_v10`; TPC-DS and TPC-DS OBT Q58; Read Primitives
  `list_transform`.
- **Measured**: at scale factor 1 on chDB (not ClickHouse Server or Cloud),
  no TPC-H row or amount changed; the largest effect was the last printed
  digit of Q14.
- **Not affected**: the four Write Primitives price updates, which have
  ClickHouse text that stores the same cents as DuckDB.
- **Verify**: remove this entry when the SQLGlot fork rewrites fractional
  literals beside amounts to `Decimal` and the queries above return decimals.

## Spark Connect 4.0 closes a thread pool that every session shares

- **Symptom**: a remote Velox run fails with `RuntimeError: cannot schedule new
  futures after shutdown`, and every later Spark statement in the process fails
  the same way. Seen once in six hosted TPC-DI reader jobs with the pyspark
  4.0.2 client.
- **Cause**: `SparkSession.__del__` closes the client, which shuts down one
  release pool shared by all sessions. If Python collects a session on a thread
  of that pool, the thread cannot join itself, so the closed pool stays in
  place.
- **Workaround**: `_keep_until_exit` in `benchbox/platforms/velox.py` keeps a
  reference to every remote session, so none is collected during a run. Closing
  a session still releases it on the server.
- **Upstream**: the pyspark 4.2.0 client closes the pool only when it is idle
  and does not wait for its threads.
- **Verify**: remove this entry and `_keep_until_exit` when the Velox server and
  its matching client no longer use Spark 4.0, and the client's
  `ExecutePlanResponseReattachableIterator` has `shutdown_threadpool_if_idle`.
