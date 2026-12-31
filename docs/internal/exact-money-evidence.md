<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Exact money: what has been tested on each platform

BenchBox stores, adds, subtracts and multiplies money as exact decimals. An average or ratio divides exact totals once,
at the end. [The workaround index](../platforms/workaround-index.md) names the queries that do not.

pandas and Dask DataFrames are the exception. Outside TPC-DI they use floating-point money for now, because exact
decimals exceeded the acceptance run's time and memory limits
([run 52790302325](https://github.com/BenchBox-dev/BenchBox/actions/runs/52790302325)). Their results are labelled
`float`.

This page records what was tested at commit `42cc46a6be`, merged unchanged as `cb22688e60` on 2026-12-30. A result covers
only the cases listed. A platform that shares an adapter with a tested one is still listed as not run.

## Exact in tested cases

TPC-DI at scale factor 3 was loaded on 19 engines and every exported warehouse table was compared with DuckDB. All 19
were identical, with matching decimal scale
([run 52648974430](https://github.com/BenchBox-dev/BenchBox/actions/runs/52648974430)).

| Mode | Platforms | Tested beyond TPC-DI |
|---|---|---|
| SQL | `duckdb` | The reference for the other comparisons |
| SQL | `datafusion` | TPC-H money columns are decimal; fractional literals; totals of divided amounts |
| SQL | `clickhouse-local`, `clickhouse-server` | TPC-DS and TPC-DS OBT Q4 and Q66 totals; TPC-H column types on `clickhouse-local` |
| SQL | `cedardb` | TPC-DS and TPC-DS OBT Q4 and Q66 totals; TPC-H Parquet totals |
| SQL | `gizmosql` | TPC-H and TPC-DS Parquet totals |
| SQL | `trino` | Delta Lake and Iceberg loads match text loads |
| SQL | `ducklake`, `postgresql`, `hardcharger`, `starrocks`, `databend`, `doris`, `pyspark` | Nothing more |
| SQL | `questdb` (not in the TPC-DI run) | Sums and products equal DuckDB on small tables; TPC-H Parquet totals |
| DataFrame | `polars`, `datafusion` | TPC-H 22 of 22 and TPC-DS 103 of 103 match DuckDB |
| DataFrame | `pandas`, `dask` | Nothing more. Exact in TPC-DI only |
| DataFrame | `pyspark` | Loading, and TPC-H Q8, Q11 and Q15 |
| DataFrame | `lakesail` | Nothing more |

The DataFrame query counts come from
[run 52633464118](https://github.com/BenchBox-dev/BenchBox/actions/runs/52633464118) at scale factor 0.01, on the earlier
commit `48beaf0c03`. That run failed overall, because it also counts approximate queries and queries that BenchBox skips.

## Totals only

Loaded totals were compared for some formats, but query arithmetic was not: `presto` and `singlestore` in CI, and
`timescaledb` and `paradedb` only in a local run that CI has not repeated.

## Refused

`sqlite` in SQL mode and `cudf` in DataFrame mode stop before generating data for a benchmark with `DECIMAL` columns.

## Not run

Every other registered platform, including all cloud platforms and Databricks and Snowpark DataFrames, has no money
evidence.

## Automated checks

- `tests/unit/core/test_money_schemas.py`: every benchmark schema, every type map, and an exact-money test or refusal for
  each DataFrame engine.
- `tests/unit/core/test_money_queries.py`: every catalog query on DuckDB, with each exception named.
- `tests/unit/platforms/dataframe/test_exact_money.py` and `tests/unit/platforms/test_exact_money_sql_engines.py`: loading
  and arithmetic on the engines.

These checks do not cover Write Primitives and Transaction Primitives operations, TPC-DI transformations, TPC-DS data
maintenance or the TPC refresh functions. On platforms other than DuckDB, the query check says nothing about how the
engine calculates.
