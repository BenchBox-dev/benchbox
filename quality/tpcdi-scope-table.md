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
| `citus` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)) |
| `clickhouse` | SQL | SQL | family | reuses the clickhouse-local profile; tpcdi-local-family-coverage-20261220 |
| `clickhouse-cloud` | SQL | SQL | blocked | cloud spend |
| `clickhouse-local` | SQL | SQL | supported | admitted profile, SQL mode, chdb 4.5.0, largest scale factor passed 10 |
| `clickhouse-server` | SQL | SQL | supported | admitted profile, SQL mode, server 26.11, largest scale factor passed 5 |
| `cudf` | DataFrame | DataFrame | blocked | hardware |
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
| `firebolt` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `gizmosql` | SQL | SQL | supported | admitted profile, SQL mode, server 1.42.5, largest scale factor passed 5 |
| `glue` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `glue` | SQL | SQL, DataFrame | blocked | cloud spend |
| `hardcharger` | SQL | SQL | supported | admitted profile, SQL mode, server 2.15.1, largest scale factor passed 5 |
| `influxdb` | SQL | SQL | family | reuses the datafusion profile; tpcdi-local-family-coverage-20261220 |
| `lakesail` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, server 0.8.0, largest scale factor passed 5 |
| `lakesail` | SQL | SQL, DataFrame | planned | tpcdi-27-platform-lakesail-20261120 |
| `motherduck` | SQL | SQL | blocked | cloud spend |
| `pandas` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, pandas 3.0.5, largest scale factor passed 5 |
| `paradedb` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)) |
| `pg-duckdb` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `pg-mooncake` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)) |
| `polars` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, polars 2.1.0, largest scale factor passed 10 |
| `postgresql` | SQL | SQL | supported | admitted profile, SQL mode, server 18.6, largest scale factor passed 3 |
| `presto` | SQL | SQL | planned | tpcdi-26-platform-presto-20261120; deferred by owner |
| `pyspark` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, pyspark 4.2.0, largest scale factor passed 3 |
| `pyspark` | SQL | SQL, DataFrame | supported | admitted profile, SQL mode, pyspark 4.2.0, largest scale factor passed 5 |
| `quanton` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `quanton` | SQL | SQL, DataFrame | blocked | cloud spend |
| `questdb` | SQL | SQL | planned | tpcdi-local-family-coverage-20261220 |
| `redshift` | SQL | SQL | blocked | cloud spend |
| `singlestore` | SQL | SQL | planned | tpcdi-local-family-coverage-20261220 |
| `snowflake` | SQL | SQL | blocked | cloud spend; tpcdi-29-platform-snowflake-20261120 |
| `snowpark-connect` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `snowpark-connect` | SQL | SQL, DataFrame | blocked | cloud spend |
| `spark` | SQL | SQL | planned | tpcdi-local-family-coverage-20261220 |
| `sqlite` | SQL | SQL | planned | tpcdi-local-family-coverage-20261220 |
| `starburst` | SQL | SQL | blocked | cloud spend |
| `starrocks` | SQL | SQL | supported | admitted profile, SQL mode, server 4.1.8, largest scale factor passed 5 |
| `synapse` | SQL | SQL | blocked | cloud spend |
| `synapse-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `synapse-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `timescaledb` | SQL | SQL | out | a run would only repeat PostgreSQL, the extension does no TPC-DI work ([run 51368928051](https://github.com/BenchBox-dev/benchbox/actions/runs/51368928051)) |
| `trino` | SQL | SQL | supported | admitted profile, SQL mode, server 484, largest scale factor passed 5 |
| `velox` | SQL | SQL | supported | admitted profile, SQL mode, server 1.8.0, largest scale factor passed 3 |
