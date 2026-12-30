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

`decimal_arithmetic` divides the extended price by the positive quantity
as `DECIMAL(38,23)`. It keeps terminating prices, including half cents,
exact. For a recurring price, it truncates toward zero after 23 fractional
digits. The query stops if an operand does not fit `DECIMAL(15,2)` or a
terminating price needs more than 23 fractional digits.

In SQL mode, BenchBox supplies exact division for the DuckDB, DataFusion,
PostgreSQL, ClickHouse and BigQuery dialects. It refuses this query on
CedarDB, pg_duckdb, pg_mooncake, Firebolt and dialects without an exact
implementation. Use an adapter-created connection for direct PostgreSQL
runs: a raw driver connection does not identify the engine behind it.

## pandas groups exact amounts more slowly

- **Symptom**: pandas DataFrame queries that group by many keys take longer
  than they did with floating-point amounts.
- **Reason**: pandas adds exact decimals one value at a time. BenchBox keeps
  pandas' own grouping, so that a result measures pandas and not another
  library.
- **Measured cost**: one sum over 200,000 rows took 772 ms with exact amounts
  and 9.7 ms with floating point for 20,000 groups. For 24 groups it took
  9.5 ms and 2.0 ms. Your figures will differ.
- **Comparing results**: do not compare pandas timings from before and after
  this change.

## Queries that can return floating-point results from exact amounts

- **Symptom**: amounts are stored exactly, but these queries return a
  floating-point result.
- **TPC-DS and TPC-DS OBT Q4 and Q66**: the published text divides each row
  before it adds. DuckDB, DataFusion SQL and QuestDB do that in floating point.
  ClickHouse and CedarDB receive an equal form that adds exact amounts. In
  DataFrame mode, pandas and Dask are exact in Q4 and the other engines are not;
  all of them add exact amounts in Q66 and divide once.
- **TPC-DS and TPC-DS OBT Q23**: all totals are exact. Most engines compare them
  with a floating-point threshold (95% of the highest total). DataFusion SQL in
  TPC-DS, pandas and Dask use an exact threshold.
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
  every catalog query and fails if a query outside this list does the same. It
  does not detect a division by an average, as in Q58.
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
