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

`benchbox.ReadPrimitives` passes `execute_query` to the class that it wraps. The
facades `benchbox.DataVault`, `benchbox.CoffeeShop`, `benchbox.ClickBench`,
`benchbox.SSB`, `benchbox.AMPLab` and `benchbox.H2ODB` have only the
`BaseBenchmark` methods `run_query` and `run_benchmark`, which send raw SQL.

## Run a raw-SQL benchmark on another database

Ask `get_queries` for the dialect, and run the text yourself:

```python
queries = benchmark.get_queries(dialect="sqlite")
rows = connection.execute(queries["Q1.1"]).fetchall()
```

## How Read Primitives finds the dialect

1. The `dialect` attribute of the connection, if it names a dialect that
   BenchBox knows. `standard` and `ansi` do not count.
   `benchbox.core.connection.DatabaseConnection(connection, dialect="sqlite")` sets it.
2. Otherwise the driver module of the connection, such as `sqlite3`, `duckdb`
   or `psycopg`.

If neither names a known dialect, the source SQL is sent unchanged. The sampling
queries have no source SQL that is safe to send, so they raise
`QuerySkippedError` instead.

A query that the catalog skips on the dialect raises `QuerySkippedError` from
`execute_query`. `run_benchmark` records it as a failed iteration with that
message. Translation is outside the query timer.

## Power tests on a connection that you opened

`PlatformAdapter.run_power_test(benchmark, connection=connection)` runs TPC-H
and TPC-DS on your connection and leaves it open. Know these limits:

- Before the first query, BenchBox checks the database as it does when
  `benchbox run` reuses one: tables, row counts for the scale factor, tuning
  records and refresh changes. If they do not fit the run, it raises
  `RuntimeError` and changes nothing.
- The run uses the connection as you configured it. Options of the adapter that
  apply when it connects have no effect. On DuckDB the result records the
  settings of your connection. On other platforms it still records the options
  of the adapter, so build the adapter with the settings of your connection.
- Some adapters set session options for the benchmark. They stay set.
- The run commits after each query. If the driver reports that your connection
  has an open transaction, BenchBox raises `RuntimeError` and leaves the
  transaction open. DuckDB, psycopg and drivers with an `in_transaction`
  attribute report it. Commit or roll back first on other drivers. A
  transaction that the run itself leaves open is rolled back at the end.
- TPC-H refresh functions, and throughput, maintenance and combined runs, open
  connections of their own. They refuse a connection that you pass in.
- `run_power_test` refuses `official=True`. Use `benchbox run --official`.
- Some steps use `connection.cursor()`. On DuckDB that is a new session, so the
  tables must be in the default schema and must not be temporary or uncommitted.

`TPCDSBenchmark.run_power_test(connection)` does not commit. Before the first
query it counts the rows of each table. If they do not fit the scale factor, or
if a query is missing from the stream, `success` is `False` and `power_at_size`
is 0.
