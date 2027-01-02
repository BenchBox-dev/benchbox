# SQL dialects in direct execution methods

A benchmark object can run its queries on a connection that you opened, without
a platform adapter. This page states which SQL text each of these methods
sends.

`benchbox run` and `PlatformAdapter.run_benchmark()` are not covered here. They
always translate to the platform's dialect.

## Contract

| Class | Methods | SQL sent | Source dialect |
|---|---|---|---|
| `ReadPrimitivesBenchmark` | `execute_query`, `run_benchmark` | Translated to the connection's dialect | Netezza/PostgreSQL |
| `TPCDSBenchmark` | `run_power_test` | Translated to the `dialect` argument | Netezza |
| `BaseBenchmark` (`benchbox.base`) | `run_query`, `run_benchmark` | Raw: `get_query(query_id, params=params)` | That of the benchmark |
| `BaseBenchmark` (`benchbox.core.base_benchmark`) | `execute_query` | Abstract: each subclass decides | That of the benchmark |
| `DataVaultBenchmark` | `execute_query` | Raw | DuckDB |
| `CoffeeShopBenchmark` | `execute_query`, `run_benchmark` | Raw | Netezza/PostgreSQL |
| `ClickBenchBenchmark` | `execute_query`, `run_benchmark` | Raw | ClickHouse |
| `SSBBenchmark` | `execute_query`, `run_benchmark` | Raw | Netezza/PostgreSQL |
| `AMPLabBenchmark` | `execute_query`, `run_benchmark` | Raw | Netezza/PostgreSQL |
| `H2OBenchmark` | `execute_query`, `run_benchmark` | Raw | Netezza/PostgreSQL |

Raw means that the method sends the text of `get_query()` unchanged. It does not
look at the connection. A query can fail with a syntax error when the database
does not accept the source dialect.

The facades `benchbox.ReadPrimitives`, `benchbox.DataVault`, `benchbox.CoffeeShop`,
`benchbox.ClickBench`, `benchbox.SSB`, `benchbox.AMPLab` and `benchbox.H2ODB`
follow the class that they wrap.

## Run a raw-SQL benchmark on another database

Ask `get_queries` for the dialect, and run the text yourself:

```python
queries = benchmark.get_queries(dialect="sqlite")
rows = connection.execute(queries["Q1.1"]).fetchall()
```

## How Read Primitives finds the dialect

1. The `dialect` attribute of the connection, if it is a non-empty string.
   `benchbox.core.connection.DatabaseConnection(connection, dialect="sqlite")` sets it.
2. Otherwise the driver module of the connection, such as `sqlite3`, `duckdb`
   or `psycopg`.

If neither names a known dialect, the source SQL is sent unchanged.

A query that the catalog skips on the dialect raises `QuerySkippedError` from
`execute_query`. `run_benchmark` records it as a failed iteration with that
message. Translation is outside the query timer.
