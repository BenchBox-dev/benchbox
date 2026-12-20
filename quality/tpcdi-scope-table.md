# TPC-DI scope table

One row per platform in the platform manifest and execution mode it offers. Regenerate it with `uv run -- python scripts/check_tpcdi_scope_table.py --write`; `make tpcdi-scope-table-check` fails when it drifts from the manifest, the admitted TPC-DI profiles or `benchbox/core/tpcdi/scope_dispositions.json`.

A platform with no recorded disposition is `not evaluated`.

| Platform | Mode | Disposition | Detail |
| --- | --- | --- | --- |
| `athena` | SQL | blocked | cloud spend |
| `athena-spark` | DataFrame | blocked | cloud spend |
| `athena-spark` | SQL | blocked | cloud spend |
| `bigquery` | SQL | blocked | cloud spend; tpcdi-28-platform-bigquery-20261120 |
| `cedardb` | SQL | planned | tpcdi-24-platform-cedardb-20261120 |
| `citus` | SQL | family | reuses the postgresql profile |
| `clickhouse` | SQL | family | reuses the clickhouse-local profile |
| `clickhouse-cloud` | SQL | blocked | cloud spend |
| `clickhouse-local` | SQL | supported | admitted profile, SQL mode |
| `clickhouse-server` | SQL | family | reuses the clickhouse-local profile |
| `cudf` | DataFrame | blocked | hardware |
| `dask` | DataFrame | planned | tpcdi-dataframe-dask-20261220 |
| `databend` | SQL | blocked | cloud spend |
| `databricks` | DataFrame | blocked | cloud spend; tpcdi-30-platform-databricks-20261120 |
| `databricks` | SQL | blocked | cloud spend; tpcdi-30-platform-databricks-20261120 |
| `databricks-df` | DataFrame | blocked | cloud spend |
| `databricks-df` | SQL | blocked | cloud spend |
| `datafusion` | DataFrame | planned | tpcdi-dataframe-datafusion-20261220 |
| `datafusion` | SQL | supported | admitted profile, SQL mode |
| `dataproc` | DataFrame | blocked | cloud spend |
| `dataproc` | SQL | blocked | cloud spend |
| `dataproc-serverless` | DataFrame | blocked | cloud spend |
| `dataproc-serverless` | SQL | blocked | cloud spend |
| `doris` | SQL | planned | tpcdi-22-platform-doris-20261120 |
| `duckdb` | SQL | supported | admitted profile, SQL mode |
| `ducklake` | SQL | family | reuses the duckdb profile |
| `emr-serverless` | DataFrame | blocked | cloud spend |
| `emr-serverless` | SQL | blocked | cloud spend |
| `fabric-lakehouse` | SQL | blocked | cloud spend |
| `fabric-spark` | DataFrame | blocked | cloud spend |
| `fabric-spark` | SQL | blocked | cloud spend |
| `fabric_dw` | SQL | blocked | cloud spend |
| `firebolt` | SQL | blocked | cloud spend |
| `gizmosql` | SQL | family | reuses the duckdb profile |
| `glue` | DataFrame | blocked | cloud spend |
| `glue` | SQL | blocked | cloud spend |
| `hardcharger` | SQL | family | reuses the duckdb profile |
| `influxdb` | SQL | family | reuses the datafusion profile |
| `lakesail` | DataFrame | planned | tpcdi-dataframe-lakesail-20261220 |
| `lakesail` | SQL | planned | tpcdi-27-platform-lakesail-20261120 |
| `motherduck` | SQL | blocked | cloud spend |
| `pandas` | DataFrame | planned | tpcdi-dataframe-pandas-20261121 |
| `paradedb` | SQL | family | reuses the postgresql profile |
| `pg-duckdb` | SQL | family | reuses the postgresql profile |
| `pg-mooncake` | SQL | family | reuses the postgresql profile |
| `polars` | DataFrame | supported | admitted profile, DataFrame mode |
| `postgresql` | SQL | planned | tpcdi-21-platform-postgresql-20261120 |
| `presto` | SQL | planned | tpcdi-26-platform-presto-20261120; deferred by owner |
| `pyspark` | DataFrame | planned | tpcdi-dataframe-pyspark-20261220 |
| `pyspark` | SQL | planned | tpcdi-platform-pyspark-sql-20261220 |
| `quanton` | DataFrame | blocked | cloud spend |
| `quanton` | SQL | blocked | cloud spend |
| `questdb` | SQL | not evaluated |  |
| `redshift` | SQL | blocked | cloud spend |
| `singlestore` | SQL | not evaluated |  |
| `snowflake` | SQL | blocked | cloud spend; tpcdi-29-platform-snowflake-20261120 |
| `snowpark-connect` | DataFrame | blocked | cloud spend |
| `snowpark-connect` | SQL | blocked | cloud spend |
| `spark` | SQL | not evaluated |  |
| `sqlite` | SQL | not evaluated |  |
| `starburst` | SQL | blocked | cloud spend |
| `starrocks` | SQL | planned | tpcdi-23-platform-starrocks-20261120 |
| `synapse` | SQL | blocked | cloud spend |
| `synapse-spark` | DataFrame | blocked | cloud spend |
| `synapse-spark` | SQL | blocked | cloud spend |
| `timescaledb` | SQL | family | reuses the postgresql profile |
| `trino` | SQL | planned | tpcdi-25-platform-trino-20261120 |
| `velox` | SQL | not evaluated |  |
