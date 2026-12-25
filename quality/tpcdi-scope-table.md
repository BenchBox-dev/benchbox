# TPC-DI scope table

One row per platform in the platform manifest and execution mode it offers. Regenerate it with `uv run -- python scripts/check_tpcdi_scope_table.py --write`; `make tpcdi-scope-table-check` fails when it drifts from the manifest, the admitted TPC-DI profiles or `benchbox/core/tpcdi/scope_dispositions.json`.

A platform with no recorded disposition is `not evaluated`.

| Platform | Mode | Declared modes | Disposition | Detail |
| --- | --- | --- | --- | --- |
| `athena` | SQL | SQL | blocked | cloud spend |
| `athena-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `athena-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `bigquery` | SQL | SQL | blocked | cloud spend; tpcdi-28-platform-bigquery-20261120 |
| `cedardb` | SQL | SQL | supported | admitted profile, SQL mode, server v2026-12-02 |
| `citus` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `clickhouse` | SQL | SQL | family | reuses the clickhouse-local profile; tpcdi-local-family-coverage-20261220 |
| `clickhouse-cloud` | SQL | SQL | blocked | cloud spend |
| `clickhouse-local` | SQL | SQL | supported | admitted profile, SQL mode, chdb 4.5.0 |
| `clickhouse-server` | SQL | SQL | family | reuses the clickhouse-local profile; tpcdi-local-family-coverage-20261220 |
| `cudf` | DataFrame | DataFrame | blocked | hardware |
| `dask` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, dask 2026.8.0 |
| `databend` | SQL | SQL | planned | tpcdi-local-family-coverage-20261220 |
| `databricks` | DataFrame | SQL, DataFrame | blocked | cloud spend; tpcdi-30-platform-databricks-20261120 |
| `databricks` | SQL | SQL, DataFrame | blocked | cloud spend; tpcdi-30-platform-databricks-20261120 |
| `databricks-df` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `databricks-df` | SQL | SQL, DataFrame | blocked | cloud spend |
| `datafusion` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, datafusion 55.0.0 |
| `datafusion` | SQL | SQL, DataFrame | supported | admitted profile, SQL mode, datafusion 55.0.0 |
| `dataproc` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `dataproc` | SQL | SQL, DataFrame | blocked | cloud spend |
| `dataproc-serverless` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `dataproc-serverless` | SQL | SQL, DataFrame | blocked | cloud spend |
| `doris` | SQL | SQL | supported | admitted profile, SQL mode, server 4.0.3 |
| `duckdb` | SQL | SQL | supported | admitted profile, SQL mode, duckdb 2.0.1 |
| `ducklake` | SQL | SQL | family | reuses the duckdb profile; tpcdi-local-family-coverage-20261220 |
| `emr-serverless` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `emr-serverless` | SQL | SQL, DataFrame | blocked | cloud spend |
| `fabric-lakehouse` | SQL | SQL | blocked | cloud spend |
| `fabric-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `fabric-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `fabric_dw` | SQL | SQL | blocked | cloud spend |
| `firebolt` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `gizmosql` | SQL | SQL | family | reuses the duckdb profile; tpcdi-local-family-coverage-20261220 |
| `glue` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `glue` | SQL | SQL, DataFrame | blocked | cloud spend |
| `hardcharger` | SQL | SQL | family | reuses the duckdb profile; tpcdi-local-family-coverage-20261220 |
| `influxdb` | SQL | SQL | family | reuses the datafusion profile; tpcdi-local-family-coverage-20261220 |
| `lakesail` | DataFrame | SQL, DataFrame | planned | tpcdi-dataframe-lakesail-20261220 |
| `lakesail` | SQL | SQL, DataFrame | planned | tpcdi-27-platform-lakesail-20261120 |
| `motherduck` | SQL | SQL | blocked | cloud spend |
| `pandas` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, pandas 3.0.5 |
| `paradedb` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `pg-duckdb` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `pg-mooncake` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `polars` | DataFrame | DataFrame | supported | admitted profile, DataFrame mode, polars 2.1.0 |
| `postgresql` | SQL | SQL | supported | admitted profile, SQL mode, server 18.6 |
| `presto` | SQL | SQL | planned | tpcdi-26-platform-presto-20261120; deferred by owner |
| `pyspark` | DataFrame | SQL, DataFrame | supported | admitted profile, DataFrame mode, pyspark 4.2.0 |
| `pyspark` | SQL | SQL, DataFrame | planned | tpcdi-platform-pyspark-sql-20261220 |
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
| `starrocks` | SQL | SQL | supported | admitted profile, SQL mode, server 4.1.8 |
| `synapse` | SQL | SQL | blocked | cloud spend |
| `synapse-spark` | DataFrame | SQL, DataFrame | blocked | cloud spend |
| `synapse-spark` | SQL | SQL, DataFrame | blocked | cloud spend |
| `timescaledb` | SQL | SQL | family | reuses the postgresql profile; tpcdi-local-family-coverage-20261220 |
| `trino` | SQL | SQL | planned | tpcdi-25-platform-trino-20261120 |
| `velox` | SQL | SQL | planned | tpcdi-local-family-coverage-20261220 |
