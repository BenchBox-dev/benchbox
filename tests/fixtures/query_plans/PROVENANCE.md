# Query Plan Fixture Provenance

Every sample under this directory that was synthesized from documented
EXPLAIN output (rather than captured from a running engine) carries a
sibling `<fixture>.meta.json` sidecar:

```json
{"provenance": "synthetic", "models": "<what shape it models>", "validated_against_live": false}
```

When a fixture is diffed against real engine output, keep the synthetic
file for fast no-credential coverage, add the captured file alongside it,
and flip `validated_against_live` to `true` with the engine/version noted
in `models`.

## Platform and execution-mode evidence

This inventory covers the 49 SQL and 18 DataFrame entries advertised at
`8ad17e63b9`, plus the deprecated `clickhouse` SQL alias. A shared parser
does not verify an engine. A recorded plan verifies only the shapes in the
fixture, not the engine's current release or every field it can print.

| Mode | Platforms | Evidence and limits |
|---|---|---|
| SQL | `duckdb`, `sqlite`, `postgresql`, `datafusion`, `cedardb`, `questdb` | Captured cases in `tests/unit/query_plans/parser_conformance/`. Checks include field changes, public export and reload. PostgreSQL does not print the limit value; SQLite's query plan omits most expressions. |
| SQL | `clickhouse-server`, `trino`, `presto` | Recorded shapes below and live plan assertions in [run 52188813131](https://github.com/BenchBox-dev/BenchBox/actions/runs/52188813131). |
| SQL | `clickhouse-local`, `databend`, `doris`, `singlestore`, `spark` | Recorded shapes below. Linux chDB also ran both plan and pipeline checks. Doris defaults to SHAPE PLAN; its VERBOSE option prints additional fields. |
| SQL | `gizmosql`, `hardcharger` | Local single-node probes on GizmoSQL 1.42.5 and Hardcharger 2.15.1: filtered grouped scan, static and analyzed, repeated and changed predicate. No distributed verification. |
| SQL | `ducklake` | Live filtered, grouped scan on a local catalog with DuckDB 2.0.1. No remote catalog verification. |
| SQL | `pyspark` | Live PySpark 4.2.0 local Parquet view. Separate from DataFrame capture. |
| SQL | `bigquery` | Live completed-job stages for a grouped scan, plus offline job statistics below. Not a dry-run estimate. |
| SQL | `lakesail` | Recorded TPC-H SQL plans Q1–22. Q8 needed retained operator details to interpret truncated text. |
| SQL | `velox` | Recorded Spark Connect probe and partial native plans. The complete probe did not show a native operator. |
| SQL | `pg-mooncake` | Local PostgreSQL 18 and pg_mooncake 0.2.0 produced 14 `DuckDBScan` plans from three mirrored tables. This does not qualify standalone pg_duckdb. |
| SQL | `pg-duckdb` | Local PostgreSQL 18.1 with pg_duckdb 1.1.0 on 2026-12-29. Filter, grouping, `HAVING`, join and limit queries, with and without `ANALYZE`: all 10 repeats matched and all 10 changed queries differed. The historical wrapper replay below checks refusal. |
| SQL | `citus` | Local single node, PostgreSQL 17.6 with Citus 13.2-1 under amd64 emulation, on 2026-12-29. The same 10 cases were captured and refused as not comparable, because Citus prints one worker task by default. No multi-node verification; `citus.explain_all_tasks` is untested. |
| SQL | `athena`, `clickhouse-cloud`, `firebolt`, `redshift`, `snowflake`, `synapse` | Published examples replayed offline. Current driver coverage and independent one-change pairs remain unverified. |
| SQL | `fabric_dw` | Constructed text cases only. Warehouse XML output does not verify the adapter's text command. |
| SQL | `paradedb`, `timescaledb` | Local PostgreSQL 18.6 change checks below, and offline replays. A custom scan without visible child steps cannot establish equality. |
| SQL | `motherduck`, `starburst`, `clickhouse` (deprecated), `databricks`, `databricks-df` | Unverified routes. Neither parser reuse nor a different execution mode establishes support. |
| SQL | `athena-spark`, `dataproc`, `dataproc-serverless`, `emr-serverless`, `fabric-lakehouse`, `fabric-spark`, `glue`, `influxdb`, `quanton`, `snowpark-connect`, `starrocks`, `synapse-spark` | No adapter plan capture. |
| DataFrame | `polars`, `datafusion` | Real frames in the parser and captured-content tests. Polars reports the optimized plan, not proof of GPU or streaming execution. |
| DataFrame | `lakesail` | Recorded Spark Connect plans below. |
| DataFrame | `pyspark` | Live PySpark 4.2.0 local DataFrame, repeated and changed filter on a Parquet view. |
| DataFrame | `pandas`, `dask`, `cudf` | No BenchBox plan capture. Dask itself is lazy. |
| DataFrame | `athena-spark`, `databricks`, `databricks-df`, `dataproc`, `dataproc-serverless`, `emr-serverless`, `fabric-spark`, `glue`, `quanton`, `snowpark-connect`, `synapse-spark` | Advertised but not selectable through the DataFrame adapter factory. Recorded Photon Q1 and Q3 parser checks do not verify current capture. |

### Local change checks, December 2026

These were one-off checks of small tables. They were not a benchmark run or a
recurring CI job, and the raw output was not kept. No hosted engine was
checked. Databricks shares the Spark parser and stays unverified.

Most ran on one Mac on 29 and 30 December 2026. The versions of LakeSail,
CedarDB, SQLite and chDB were not written down then, so those four checks were
repeated on 1 January 2027 at commit `75fc3b012c`: chDB and SQLite on the Mac,
CedarDB and LakeSail in a temporary GitHub Actions job on x86_64 Linux, which
also repeated chDB and SQLite (3.55.0) with the same results.

Each engine ran 12 kinds of query change plus an unchanged repeat, except
where the result says otherwise. No repeat was unstable in the final runs.

| Engine and version | Date | Result |
|---|---|---|
| PostgreSQL 18.6 | 29–30 December 2026 | All 12 changes detected. |
| TimescaleDB on PostgreSQL 18.6 | 29–30 December 2026 | All 12 changes detected. |
| ParadeDB on PostgreSQL 18.6 | 29–30 December 2026 | All 12 changes detected. |
| pg_mooncake on PostgreSQL 18.0 | 29–30 December 2026 | All 12 changes detected. |
| Trino 484 | 29–30 December 2026 | All 12 changes detected. |
| Presto 0.297 | 29–30 December 2026 | All 12 changes detected. |
| DataFusion 55.0.0 | 29–30 December 2026 | All 12 changes detected. |
| PySpark 4.2.0 (ordinary, cached and v2 scans) | 29–30 December 2026 | All 12 changes detected. |
| LakeSail 0.8.0 (PySpark client 4.2.0) | 1 January 2027 | All 12 changes detected. |
| Databend 1.2.925 | 29–30 December 2026 | All 12 changes detected. |
| chDB 4.5.0 (ClickHouse 26.11.1.1) on external Parquet | 1 January 2027 | All 12 changes detected. |
| CedarDB v2026-12-02 | 1 January 2027 | 11 of 12 changes detected. The parser of that date missed a changed column inside `UNION ALL`; a test on recorded plans now covers it. |
| SQLite 3.53.1 | 1 January 2027 | 4 step changes, all detected. |

Those 12 changes are not every possible change. On 2 January 2027 a review
changed one printed value at a time in the recorded plans, and found details
that the parsers did not compare. They are compared now:

- Trino, Presto and Athena: the names, order and source of output columns, and
  `Unnest` inputs, `WITH TIES` and distinct set operations (all three
  constructed).
- CedarDB: output names, and collations, grouping modes, sort types and the
  upper half of wide constants (all four constructed).
- Spark: output calculations, grouping sets, null-aware joins, and the
  arguments of `Sample`, `Generate` and `Range`. LakeSail: join output columns.
- DataFusion: join output columns, recursive unions, series bounds and
  partition filters. DuckDB: partition filters and percentage limits.
- SingleStore: output columns. Doris `VERBOSE`: window steps, set operation
  columns, and grouping sets and non-equality joins (both constructed).
  Databend: null-safe join keys, aggregate output columns and window frames.
- ClickHouse: output order, unnamed constants and the inequality of an `ASOF`
  join. SQLite: correlated subqueries.
- PostgreSQL, Doris, Databend, ClickHouse and Fabric Warehouse: the side that a
  semi or anti join keeps.
- PostgreSQL, QuestDB and Fabric Warehouse: a backward scan, when the plan has
  no sort step and relies on the scan for its order.

DuckDB, DataFusion, Spark, chDB and SQLite were checked with real queries.
The repeat and change checks also ran on Trino 484, Presto 0.297-6c8e90a,
CedarDB v2026-12-02, PostgreSQL 18.7, QuestDB 10.4.0, Databend
v1.2.925-patch-16 (HTTP) and Doris 4.0.3-rc03. Databend grouping sets,
Doris nested-loop predicates and Doris verbose output names were checked
by replaying the corresponding live captures. SingleStore and Athena
coverage comes from recorded or constructed plans, not these runs.

`tests/unit/query_plans/test_unread_plan_details.py` samples recorded plans.
It changes a value per JSON key and recognized operator type, or a value per
named text attribute per plan. It requires a reason for changes that compare
identical. Refused or incomparable mutations do not prove that a field is
read. This check can miss later occurrences of the same field, unnamed
details and steps absent from the recordings.

The following details are missing from what the engine prints. They are not
parser gaps:

- DuckDB: named calculations, and which external file a scan reads. Partition
  and file filters are printed and compared.
- ClickHouse: a null-safe join looks the same as an ordinary join (server
  26.8.46.6), and a constant with an alias, such as `2 AS x`, is printed
  without its value.
- DataFusion 55.0.0: the step of a generated series.
- Polars DataFrame: the columns of `unique()`, and null-safe joins.
- QuestDB 10.4.0: output columns, including inside joins and set operations.
- PostgreSQL 18.7: an output alias and the exact limit in the cases checked.
  Estimated row counts are not the limit.
- Databend v1.2.925-patch-16: output order and aliases in the scans checked.
- Doris 4.0.3-rc03: the default shape plan omits many output expressions,
  grouping keys, window details, sort directions and limits. A verbose
  plan can show them, but automatic capture uses the shape plan.

Some limits come from values that an engine makes up for each run:

- Spark can number the groups of a query with more than one
  `count(DISTINCT ...)` differently in each session, so a repeat can look
  different.
- Spark seeds for sampling, `rand` and `uuid` are compared only when the plan
  shows that the query set them. Current dates and times are compared by their
  expression. A number derived from one, such as `year(current_date())`, is
  compared as printed.
- A SingleStore alias that the user chose and that looks generated, such as
  `t AS t_1`, is numbered like a generated one.
- A Trino expression longer than 1,000 characters is compared by a digest, so
  the fingerprint that ignores literals still sees the literals inside it.

Run `tests/unit/query_plans/test_parser_conformance.py` to exercise public
export, reload and comparison. Its additional recorded cases check that
different shapes remain distinguishable. They do not establish field-level
coverage for those parsers. The independent field expectations live in
`test_captured_plan_semantics.py` and `test_captured_plan_content.py`.

Use the capturing engine's identity, not the parser's, when checking
companions. The ClickHouse Local, ClickHouse Server and LakeSail tests
exercise that boundary. A related engine or different mode is not a match.

PostgreSQL custom scans can omit execution below a wrapper. The stored
properties now distinguish known omitted steps from ordinary visible child
plans. Older custom scans without that evidence are not comparable. This
does not establish coverage of the remote tasks or embedded plans.

The Firebolt field cases in `test_firebolt_parser.py` are constructed from
the [documented logical plan grammar](https://docs.firebolt.io/performance-and-observability/query-planning/inspecting-query-plans).
The Velox formatted-plan test uses the prefixes and scan form in
[Apache Gluten's Spark 4 plan](https://github.com/apache/gluten/blob/fbf5495c58bc04a2cc5be4aa68fee3ca9d696912/gluten-ut/spark40/src/test/resources/backends-velox/gluten-tpch-plan-stability/q1/explain.txt).
Neither is a live BenchBox capture. The Azure Synapse, BigQuery, Fabric
Warehouse, Firebolt, MotherDuck, Snowflake and Velox sample files have
no attributable live capture; treat them as illustrative only.
Snowflake expression cases, including `sortKey`, `rowCount` and `offset`,
are constructed parser tests, not confirmation of the warehouse wire format.
The same applies to isolated BigQuery LIMIT and OFFSET mutations.

Local Spark and DuckLake probes and the private LakeSail and Photon replays
are described in [the recorded-plan corrections](https://github.com/BenchBox-dev/BenchBox/pull/5520).
The Mooncake probe used the pinned `mooncakelabs/pg_mooncake` image
`sha256:230731437d5fb1f091c4b1f1ddb27bad419088f44119a8e2d1937ea6cf11c9aa`.
`EXPLAIN (FORMAT JSON, VERBOSE, COSTS)` printed a DuckDB operator array.
Adding `ANALYZE, BUFFERS` produced a profile with an `EXPLAIN_ANALYZE`
wrapper. Each mode included a repeated grouped scan, a changed predicate,
a changed table, a repeated inner join and a left join. The raw profile
includes the statement text and is not a public fixture.

Separate offline checks used published output, not the sample files:

- [Citus regression output](https://github.com/citusdata/citus/blob/bcb8b96c033573d41bef56034bf23e31e80ef48f/src/test/regress/expected/multi_explain.out#L107-L177)
  shows one of two tasks. A [historical pg_duckdb example](https://github.com/duckdb/pg_duckdb/issues/55#issuecomment-2706035562)
  embeds text rather than a traversable PostgreSQL child. Both are incomparable.
- [TimescaleDB 2.10.3](https://github.com/timescale/timescaledb/issues/5981)
  shows `GapFill` with aggregate and sort children over `generate_series`.
  A changed bucket width affected the fingerprint. There was no base table.
- ParadeDB's [base scans](https://github.com/paradedb/paradedb/blob/64d730240df14ced8b2299a9a1fdf5592b5a086c/pg_search/tests/pg_regress/expected/recursive_estimates.out#L866-L1015)
  and [aggregate scan](https://github.com/paradedb/paradedb/blob/64d730240df14ced8b2299a9a1fdf5592b5a086c/pg_search/tests/pg_regress/expected/json_aggregate.out#L395-L450)
  preserve the named relations. These custom scans and a separate
  [0.25.5 example](https://github.com/paradedb/paradedb/issues/6157) with
  embedded DataFusion output all refuse comparison.
- [Athena](https://www.naddison.com/blog/2024_12_03_athena_execution_plans_types_and_formats/)
  uses explicit logical JSON in the replay. This does not prove the default mode.
  [ClickHouse Cloud](https://github.com/ClickHouse/ClickHouse/issues/44538)
  exposed a scan, sort and limit.
- [Redshift 1.0.40182](https://github.com/aws/amazon-redshift-jdbc-driver/issues/63)
  returned the same text four times through JDBC. This does not cover Spectrum.
- [Fabric Warehouse Q5](https://github.com/sdebruyn/fabric-dw-mcp-cli/blob/9564e66dca8fce610679545d8ece7cb42f5d7903/tests/unit/cli/fixtures/tpch_q5_fabric.sqlplan)
  and Q9 use ShowPlan XML 1.605 on build 18.0.177.115, not `SHOWPLAN_TEXT`.

- BigQuery [job statistics](https://github.com/karlarao/bq_sql_tuning/blob/3ff663b43dca1bc1364953afd2b669c0e37cdd73/myjob.export2.json)
  and [TPC-DS Q1](https://github.com/snithish/tpc-ds_big-query/blob/eaead84f73bbcd3cde7c28cd338f303f11e383e4/results/scale_3/query1_1570991861-stat.json):
  read only `statistics.query.queryPlan`. The engine versions are unknown.
- [Firebolt 4.26.0](https://docs.firebolt.io/reference-sql/commands/queries/explain):
  the default logical example has six operators and two type annotations.
- [Snowflake JSON EXPLAIN](https://docs.snowflake.com/en/sql-reference/sql/explain):
  the `JoinFilter` above the second table scan filters rows; it is not a third scan.
- [Synapse distributed EXPLAIN](https://github.com/MicrosoftDocs/sql-docs/blob/d49f59f1c6ae568ac3cc14b97eb96b56b1287091/docs/t-sql/queries/explain-transact-sql.md#L139-L282):
  distributed steps alone cannot establish equality of local execution plans.

The regression cases use independently constructed inputs. A mutation of a
recording tests sensitivity to a field, not a second execution on that engine.

For a separate live BigQuery SQL check, the Python SDK (3.45.1) returned
completed job stages for a grouped scan of the US public Shakespeare sample.
With the result cache disabled, two executions filtering `word_count > 100`
matched and `word_count > 200` differed. The named scan, predicate, group
key, sum, descending sort and limit survived public export and reload.
This covers the completed-job path, not dry runs or every stage topology.
The service does not report an engine version. No job metadata is stored here.

For analyzed steps, DuckDB and local GizmoSQL provide operator seconds
summed over threads. PostgreSQL reports inclusive milliseconds per loop.
CedarDB reports rows per operator but time per pipeline. MotherDuck and
Hardcharger lack a verified interpretation across deployment modes; the
tree shows row counts without claiming a time. The PostgreSQL wrappers'
measurements do not describe the work inside an embedded DuckDB plan.

## Parser validation status

Captured fixtures (`<engine>_captured_<shape>.<ext>`, shapes `scan_filter`,
`join`, `aggregate`, `union`) come from the platform adapter's own
`get_query_plan` against a real engine, over two small tables
(`orders(o_id, o_cust, o_total)`, `customers(c_id, c_name, c_region)`).
Their semantic assertions live in
`tests/unit/query_plans/test_captured_plan_semantics.py`. Captured text is
unmodified except that Spark's temporary warehouse path in `Location:` is
replaced with `/tmp/spark-warehouse` and QuestDB tables carry an `lpv_` prefix.

| Parser | Fixture(s) | Live-validated |
|---|---|---|
| Presto/Trino (`presto_trino.py`) | synthetic: `presto_explain_sample.json`, `trino_explain_sample.json`, `trino_distributed_explain_sample.json`, `athena_explain_sample.json`; captured: `trino_captured_*.json`, `presto_captured_*.json` | Trino 484 (`EXPLAIN (FORMAT JSON)`, memory catalog): Yes. Presto 0.299 (`prestodb/presto`, `EXPLAIN (FORMAT JSON)`, memory catalog): Yes (`presto_captured_*.json`). Athena: No (cloud service, not reachable without credentials) |
| Trino distributed ORDER BY (`presto_trino.py`) | synthetic: `trino_distributed_orderby_sample.json`, built on Trino's fragment format with a `RemoteMerge` exchange | No |
| DuckDB (`duckdb.py`) | captured: `duckdb_pushdown_filter.json` | DuckDB 2.0.1 `EXPLAIN (FORMAT JSON)`, TPC-H SF 0.01: Yes |
| DataFusion (`datafusion.py`) | captured: `datafusion_collectleft_*.txt` | DataFusion 55.0.0 `EXPLAIN` over in-memory TPC-H SF 0.01 tables: Yes |
| ClickHouse (`clickhouse.py`) | synthetic: `clickhouse_explain_plan_sample.txt`, `clickhouse_explain_pipeline_sample.txt`; captured: `clickhouse_captured_*.txt`, `clickhouse_pipeline_captured_*.txt`, `clickhouse_chdb_captured_*.txt` | ClickHouse 25.8.33.6 server (`EXPLAIN PLAN`): Yes. `EXPLAIN PIPELINE` on the same server: Yes. chDB 3.7.2 (ClickHouse 25.8.2.1) local mode `EXPLAIN PLAN`: Yes. The local capture used `uv run --with chdb==3.7.2` because the then-pinned chDB 4.1.6 failed to load on macOS. |
| Spark (`spark.py`) | synthetic: `spark_explain_sample.txt`; captured: `spark_captured_*.txt` | Spark 4.2.0 `local[1]` (`EXPLAIN EXTENDED`): Yes |
| LakeSail (`spark.py` via the `lakesail` registration) | captured: `lakesail_captured_*.txt` | LakeSail Sail through `pysail` 0.7.3 over Spark Connect, DataFrame `explain(extended=True)` captured with the DataFrame adapter's own `capture_query_plan`: Yes. Physical plans are DataFusion-style (`DataSourceExec`, `HashJoinExec`), so scans are named from the logical-plan `TableScan` names when present (catalog tables, directory-per-table) and from the file stem for `read.parquet` temp views over flat `<table>.parquet` files (`lakesail_flat_captured_*.txt`) |
| Databend (`databend.py`) | synthetic: `databend_explain_sample.txt`; captured: `databend_captured_*.txt` | Databend Query v1.2.881 (`EXPLAIN`): Yes |
| QuestDB (`questdb.py`) | synthetic: `questdb_explain_sample.txt`; captured: `questdb_captured_*.txt` | QuestDB 9.3.5 (`EXPLAIN`): Yes |
| Doris (`doris.py`) | synthetic: `doris_shape_plan_sample.txt`; captured: `doris_captured_*.txt`, `doris_verbose_captured_*.txt` | Apache Doris 4.0.3 (`EXPLAIN SHAPE PLAN`): Yes. `EXPLAIN VERBOSE` (`doris_verbose_captured_*.txt`, including semi/anti/left join, top-n, window, intersect and except samples): Yes |
| CedarDB (`cedardb.py`) | captured: `cedardb_captured_*.txt` (four TPC-H and TPC-DS queries on empty tables) | CedarDB v2026-12-02 (`EXPLAIN (FORMAT JSON, VERBOSE)`): Yes |
| SingleStore (`singlestore.py`) | synthetic: `singlestore_explain_sample.txt`; captured: `singlestore_captured_*.txt` | SingleStore `singlestoredb-dev` image (memsql_version 10.8.1, linux/amd64): Yes |

`*_shapes_captured.json` and `clickhouse_chdb_actions_captured.json` hold
several captured plans each, with the engine version and statement in their
`models` field. For Velox, [a Spark 4.0.2 / Gluten 1.6.0 job](https://github.com/BenchBox-dev/BenchBox/actions/runs/51698081949/job/159812590664)
saved `sweep-after-0.01.json` in artifact `17816235702`. The Q4 and Q6
`plan_aqe_false` fields are physical fragments with elided fields, not
complete plans. They refuse comparison. The overall job failed.

[Linux chDB 4.5.0 with chdb-core 26.11.1](https://github.com/BenchBox-dev/BenchBox/actions/runs/52442101566/job/162229340399)
passed the four `EXPLAIN PLAN` and four `EXPLAIN PIPELINE` cases before
the separate ClickHouse server tests. This does not verify macOS loading.

Live hooks: `tests/integration/test_plan_capture_synthetic_parsers_live.py`
(Presto/Trino, ClickHouse, Spark) and
`tests/integration/test_misc_plan_capture_live.py`
(Databend, QuestDB, Doris, SingleStore). Each module skips unless its
engine env var is set. Each hook creates two small tables, then runs the four
shapes (scan with filter, two-table join, group-by aggregate, `UNION ALL`)
through the adapter and asserts the parsed operator types, scanned tables and
fingerprint stability. Presto/Trino hooks need a writable catalog
(`PRESTO_CATALOG` / `TRINO_CATALOG`, default `memory`); the ClickHouse hook
uses server mode on the native port (`CLICKHOUSE_PORT`, default 9000).

Live hooks added for the remaining routes: Presto (`PRESTO_HOST`), ClickHouse
`EXPLAIN PIPELINE` (`CLICKHOUSE_HOST`), chdb local mode (`CHDB_LIVE=1`, needs a
loadable `chdb`), Doris `EXPLAIN VERBOSE` (`DORIS_HOST`) and LakeSail DataFrame
capture (`LAKESAIL_ENDPOINT`, a `sc://` Spark Connect URL served by `pysail`).

`EXPLAIN PIPELINE` output carries no table names or predicates, so its
semantic assertions cover processor names, read steps and join/aggregate/union
structure only.
