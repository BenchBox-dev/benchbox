# TPC-DI scope table

One row per platform in the platform manifest and execution mode it offers. Regenerate it with `uv run -- python scripts/check_tpcdi_scope_table.py --write`; `make tpcdi-scope-table-check` fails when it drifts from the manifest, the admitted TPC-DI profiles or `benchbox/core/tpcdi/scope_dispositions.json`.

A platform with no recorded disposition is `not evaluated`.

| Platform | Mode | Declared modes | Disposition | Detail |
| --- | --- | --- | --- | --- |
| `athena` | SQL | SQL | blocked | cloud spend |
| `athena-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `athena-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `bigquery` | SQL | SQL | blocked | cloud spend; tpcdi-28-platform-bigquery-20261120 |
| `cedardb` | SQL | SQL | supported | admitted profile, SQL mode, server v2026-12-02, largest scale factor passed 3 |
| `citus` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)); refused by owner decision of 2026-12-23: "Keep refusing TPC-DI on them, and record that it would only repeat PostgreSQL." |
| `clickhouse` | SQL | SQL | family | reuses the clickhouse-local profile; tpcdi-clickhouse-local-alias-20261223 |
| `clickhouse-cloud` | SQL | SQL | blocked | cloud spend |
| `clickhouse-local` | SQL | SQL | supported | admitted profile, SQL mode, chdb 4.5.0, largest scale factor passed 10 |
| `clickhouse-server` | SQL | SQL | supported | admitted profile, SQL mode, server 26.11, largest scale factor passed 5 |
| `cudf` | DataFrame | DataFrame | blocked | needs a GPU |
| `dask` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, dask 2026.8.0, largest scale factor passed 5 |
| `databend` | SQL | SQL | supported | admitted profile, SQL mode, server 1.2.925-patch-16, largest scale factor passed 5 |
| `databricks` | DataFrame | SQL, DataFrame | blocked | cloud spend; tpcdi-30-platform-databricks-20261120 |
| `databricks` | SQL | SQL, DataFrame | blocked | cloud spend; tpcdi-30-platform-databricks-20261120 |
| `databricks-df` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `databricks-df` | SQL | SQL, DataFrame | blocked | cloud spend |
| `datafusion` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, datafusion 55.0.0, largest scale factor passed 5 |
| `datafusion` | SQL | SQL, DataFrame | supported | admitted profile, SQL mode, datafusion 55.0.0, largest scale factor passed 10 |
| `dataproc` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `dataproc` | SQL | SQL, DataFrame | blocked | cloud spend |
| `dataproc-serverless` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `dataproc-serverless` | SQL | SQL, DataFrame | blocked | cloud spend |
| `doris` | SQL | SQL | supported | admitted profile, SQL mode, server 4.0.3, largest scale factor passed 5 |
| `duckdb` | SQL | SQL | supported | admitted profile, SQL mode, duckdb 2.0.1, largest scale factor passed 10 |
| `ducklake` | SQL | SQL | supported | admitted profile, SQL mode, duckdb 2.0.1, largest scale factor passed 5 |
| `emr-serverless` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `emr-serverless` | SQL | SQL, DataFrame | blocked | cloud spend |
| `fabric-lakehouse` | SQL | SQL | blocked | cloud spend |
| `fabric-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `fabric-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `fabric_dw` | SQL | SQL | blocked | cloud spend |
| `firebolt` | SQL | SQL | blocked | firebolt-core 4.31.13 and 4.32.14 keep the old rows after `BEGIN; UPDATE u SET v=1 WHERE k=1; UPDATE u SET v=2 WHERE k=2; COMMIT` (first seen as duplicate Prospect rows, [run 51689180096](https://github.com/BenchBox-dev/BenchBox/actions/runs/51689180096)), and engine 5.0.0-pre rejects `DATE 9999-12-31` (maximum 9999-12-30), which current rows require; next option: retest when one version passes both checks; tpcdi-platform-firebolt-20261223 |
| `gizmosql` | SQL | SQL | supported | admitted profile, SQL mode, server 1.42.5, largest scale factor passed 5 |
| `glue` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `glue` | SQL | SQL, DataFrame | blocked | cloud spend |
| `hardcharger` | SQL | SQL | supported | admitted profile, SQL mode, server 2.15.1, largest scale factor passed 5 |
| `influxdb` | SQL | SQL | blocked | table DDL is not supported (`CreateMemoryTable`), because its SQL is read-only ([run 51350685321](https://github.com/BenchBox-dev/BenchBox/actions/runs/51350685321), [run 51368928051](https://github.com/BenchBox-dev/BenchBox/actions/runs/51368928051)); tpcdi-local-family-coverage-20261220 |
| `lakesail` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, server 0.8.0, largest scale factor passed 5 |
| `lakesail` | SQL | SQL, DataFrame | blocked | Sail 0.8.0: on Iceberg REST, `DROP TABLE` followed by `CREATE TABLE AS SELECT` fails ([run 52032601485](https://github.com/BenchBox-dev/BenchBox/actions/runs/52032601485)), and on a Hive Metastore a dropped table keeps its data ([lakehq/sail#3443](https://github.com/lakehq/sail/issues/3443)); next option: retest with a later Sail version; tpcdi-27-platform-lakesail-20261120 |
| `motherduck` | SQL | SQL | blocked | cloud spend |
| `pandas` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, pandas 3.0.5, largest scale factor passed 5 |
| `paradedb` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)); refused by owner decision of 2026-12-23: "Keep refusing TPC-DI on them, and record that it would only repeat PostgreSQL." |
| `pg-duckdb` | SQL | SQL | planned | tpcdi-platform-pg-duckdb-20261227; deferred by owner decision of 2026-12-26: "Finish LakeSail and Velox, then start no other new TPC-DI engine until the fixes from the adversarial review are in." |
| `pg-mooncake` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)); refused by owner decision of 2026-12-23: "Keep refusing TPC-DI on them, and record that it would only repeat PostgreSQL." |
| `polars` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, polars 2.1.0, largest scale factor passed 10 |
| `postgresql` | SQL | SQL | supported | admitted profile, SQL mode, server 18.6, largest scale factor passed 3 |
| `presto` | SQL | SQL | blocked | Presto 0.297 and 0.300 omit rows from an Iceberg scan for `WHERE tier IS NULL OR NOT tier IN (1, 2, 3)`, so the audit passes 257 of 258 at SF0.01 ([prestodb/presto#28917](https://github.com/prestodb/presto/issues/28917)); next option: retest when Presto fixes the fault; tpcdi-26-platform-presto-20261120 |
| `pyspark` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, pyspark 4.2.0, largest scale factor passed 5 |
| `pyspark` | SQL | SQL, DataFrame | supported | admitted profile, SQL mode, pyspark 4.2.0, largest scale factor passed 5 |
| `quanton` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `quanton` | SQL | SQL, DataFrame | blocked | cloud spend |
| `questdb` | SQL | SQL | blocked | `VARCHAR(10)` is rejected in table DDL and `DELETE` is unsupported ([run 51350685321](https://github.com/BenchBox-dev/BenchBox/actions/runs/51350685321), [run 51368928051](https://github.com/BenchBox-dev/BenchBox/actions/runs/51368928051)); tpcdi-local-family-coverage-20261220 |
| `redshift` | SQL | SQL | blocked | cloud spend |
| `singlestore` | SQL | SQL | blocked | owner decision of 2026-12-26: "Leave SingleStore out for now, blocked on the licence its container needs." The discovery run stopped at statement 343 (`CAST AS INT`, `REGEXP_MATCH`) on the PostgreSQL profile ([run 51350685321](https://github.com/BenchBox-dev/BenchBox/actions/runs/51350685321), [run 51368928051](https://github.com/BenchBox-dev/BenchBox/actions/runs/51368928051)); next option: the owner supplies a licence key as a CI secret; tpcdi-platform-singlestore-20261223 |
| `snowflake` | SQL | SQL | blocked | cloud spend; tpcdi-29-platform-snowflake-20261120 |
| `snowpark-connect` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `snowpark-connect` | SQL | SQL, DataFrame | blocked | cloud spend |
| `spark` | SQL | SQL | family | reuses the pyspark profile; tpcdi-local-family-coverage-20261220 |
| `sqlite` | SQL | SQL | blocked | owner decision of 2026-12-26: "Keep SQLite blocked for this workstream." The discovery run stopped at statement 343 (`REGEXP_MATCH(...)[1]`; [run 51350685321](https://github.com/BenchBox-dev/BenchBox/actions/runs/51350685321), [run 51368928051](https://github.com/BenchBox-dev/BenchBox/actions/runs/51368928051)), and with no `DECIMAL` type 223 of 1,204 cash balances and 8,782 of 8,784 yields differ from DuckDB as stored; next option: a rule that rounds every money write and guards integer division; tpcdi-platform-sqlite-20261223 |
| `starburst` | SQL | SQL | blocked | cloud spend |
| `starrocks` | SQL | SQL | supported | admitted profile, SQL mode, server 4.1.8, largest scale factor passed 5 |
| `synapse` | SQL | SQL | blocked | cloud spend |
| `synapse-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `synapse-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `timescaledb` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)); refused by owner decision of 2026-12-23: "Keep refusing TPC-DI on them, and record that it would only repeat PostgreSQL." |
| `trino` | SQL | SQL | supported | admitted profile, SQL mode, server 484, largest scale factor passed 5 |
| `velox` | SQL | SQL | supported | admitted profile, SQL mode, server 1.8.0, largest scale factor passed 5 |
