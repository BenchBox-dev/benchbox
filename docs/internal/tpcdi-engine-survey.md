# TPC-DI engine survey: translation gaps and write semantics

This page records what each remaining SQL engine needs before it can run the TPC-DI
workload: which canonical statements the SQLGlot fork cannot translate, which translations
are wrong without saying so, how each engine handles row updates and multi-statement
transactions, and whether SF3 fits the heavy-work memory budget. It exists so that every
fork rewrite the engines need can ship in one fork release instead of one review finding at
a time. It changes no code.

Engines and versions surveyed:

| Engine | Version or image | How it ran |
|---|---|---|
| PostgreSQL | 18.6 (`pgvector/pgvector` image, 3 GiB) | mocker container |
| CedarDB | `cedardb/cedardb@sha256:dbbacb16…` (4 GiB) | mocker container |
| Apache Doris | 4.0.3 (`docker/doris`, 6 GiB) | mocker container; only the first start succeeded (see [Limits](#limits)) |
| StarRocks | 4.1.8 all-in-one (8 GiB) | mocker container |
| Trino | 484 (6 GiB, heap capped at 50% of container) | mocker container |
| Presto | 0.297 (4 GiB, 2.5 GiB heap) | mocker container |
| LakeSail | Sail 0.7.1 (`benchbox-lakesail:dev`, 6 GiB) | mocker container |
| SQLGlot fork | `benchbox-sqlglot` 30.40.0.7 | bundled wheel |

## Results at a glance

| Engine (dialect) | Strict render of 51 statement files | SF0.01 pipeline outcome | Row updates | Multi-statement transaction | Chosen apply strategy |
|---|---|---|---|---|---|
| PostgreSQL (`postgres`) | 20 files fail; 0 with registered rewrites | Every table's row count matches DuckDB across the historical load and both incrementals, except `DImessages` (explained below) | yes | yes | `update_insert_transaction` |
| CedarDB (`postgres`) | same as PostgreSQL | Blocked by 3 unsupported constructs in about 8 files | yes | yes | `update_insert_transaction`, after 3 new rewrites |
| Doris (`doris`) | 3 files fail | Not completed; harness and cluster setup errors | only on UNIQUE KEY merge-on-write tables | one-table `INSERT` only | `shadow_swap` |
| StarRocks (`starrocks`) | 6 files fail | Counts match DuckDB except `DimTrade`, `FactHoldings`, `FactMarketHistory` (and `DImessages`) | only on PRIMARY KEY tables, no alias | yes, but not `UPDATE` after DML on one table | `shadow_swap` |
| Trino (`trino`) | 0 files fail | With Iceberg and `update_to_rebuild`: counts match except `FactMarketHistory` and `DImessages` | Iceberg only | no (autocommit writes only) | `shadow_swap` over Iceberg |
| Presto (`presto`) | 0 files fail | Not completed; most `INSERT ... SELECT` statements rejected for type strictness | Iceberg only, simple form | no | unresolved (no connector gives update plus atomic publish) |
| LakeSail (`spark`) | 0 files fail | Not completed; several construct classes unsupported | none | none | `shadow_swap` (rebuild) |

Trino 484 cannot run the complete audit as one statement today. The statement
passes type analysis but needs 1,049 stages, and the default
`query.max-stage-count` is 150. The live Trino test runs its 130 `UNION`
branches one at a time. Trino is not admitted.

## Method

**Render.** Every canonical statement file was rendered for each dialect through the
production path: `render_sql` for the ETL files (source dialect DuckDB, `strict="raise_unsupported"`)
and `load_appendix_sql` for the four appendix files (source dialect PostgreSQL). The 51
units are 24 ingest files (17 historical, 7 that exist only for the incrementals), 11
historical transforms, 8 incremental transforms, the four appendix files and the four
statements in `benchbox/core/tpcdi/audit.py`. The ingest files were rendered the way
`prepare_sql` does for a non-native engine: `replace_table_function` for `read_csv`,
`replace_cte` for the XML step. Each dialect was rendered twice: once with no rewrites
("base"), and once with a candidate profile built only from rewrites already registered in
the fork and the approved audit modifications ("candidate"). Unsupported-construct counts
come from SQLGlot's own unsupported messages, collected without the three-message cap.

**Execute.** None of these engines has TPC-DI hooks, so the pipeline was driven by a script
kept outside the repository. A DuckDB run of the canonical pipeline at SF0.01 (a downsample
of native SF3; `CustomerMgmt.xml` parsed client-side) produced the reference row counts and
parquet snapshots of every ingest table for batches 1 to 3. On each engine the script:

1. created the schema from `TPCDISchemaManager` for the engine's dialect, adding only the
   layout clauses the engine refuses to run without (recorded below);
2. filled a relation that stands in for the `read_csv` source from DuckDB-read rows, then ran
   the rendered ingest statements against it, falling back to the parquet rows when a
   statement failed so later steps still ran;
3. ran the rendered historical transforms, the appendix validation file and each
   incremental batch, one statement at a time, recording every error and continuing;
4. compared every table's row count with the DuckDB reference after each batch.

Execution therefore tests statement translation and write semantics, not file-ingest
strategies (`ingest` in the profile), parameter binding (parameters were substituted as
literals) or column-level values. Audit results were not evaluated; the audit and
visibility statements were only checked for executing.

**Write probes.** One script per engine family created two small tables and ran the same
cases on each table format: `INSERT` (values, select, CTE), `UPDATE` in the four shapes the
ETL uses, `DELETE`, `MERGE`, `CREATE OR REPLACE TABLE`, `CTAS`, temporary table and view,
view, `TRUNCATE`, rename, and three explicit transaction cases (two-table commit, rollback,
update plus insert then rollback).

All containers ran one at a time under `make heavy-run`, were stopped afterwards, and the
generated data and databases were deleted.

## Gaps by dialect

"Strict" means `raise_unsupported` raised. "Silent" means the fork rendered the statement
without complaint and the engine rejected or mis-ran it. "Covered" names a rewrite already
registered in the fork that targets the construct; it was executed here only for PostgreSQL
and for Trino on Iceberg, so on the other engines "Covered" means "a registered rewrite
exists", not "verified". "New" is a proposed rewrite (see the
[consolidated list](#consolidated-fork-gap-list)).

### PostgreSQL and CedarDB (`postgres`)

Base strict gap: 20 of 51 files, 39 unsupported messages.

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `SELECT * EXCLUDE (...)` rendered as `EXCEPT` in the projection | 14 ingest files, 15 messages | Strict | Covered: `expand_star_exclude` |
| `TRY_CAST` | `historical/dim_security`, `historical/financial`, audit `load_audit`, `dvalues_not_stored` (8 messages) | Strict | Covered: `try_cast_to_input_check` (PostgreSQL 16 or later) |
| `LAST_VALUE(x IGNORE NULLS)` | `historical/dim_customer`, `historical/dim_account` (16 messages) | Strict | Covered for PostgreSQL: `ignore_nulls_to_array_agg`; **New for CedarDB** |
| `ARG_MAX` and `ARG_MIN` left as function calls, also inside windows | `incremental/dim_trade`, `incremental/fact_cash_balances`, both `fact_market_history` | Silent | Covered: `arg_extremes_to_array_agg`, `range_windows_to_self_join` |
| `CREATE OR REPLACE TABLE` emitted verbatim | 15 ingest files | Silent | Covered: `create_or_replace_table_to_drop_create` |
| `REGEXP_EXTRACT` emitted verbatim | 15 ingest files | Silent | Covered: `regexp_extract_to_regexp_match` |
| `boolean = integer` in the appendix | validation, audit | Silent | Covered: `flag_comparisons_to_boolean` |
| `UNION` of text and integer in the audit | audit | Silent | Covered: `type_union_null_batch_column` |
| `MessageData` (text) compared with a number | audit | Silent | Covered: `cast_message_data_to_bigint` |

With the candidate profile (`range_windows_to_self_join`, `ignore_nulls_to_array_agg`,
`arg_extremes_to_array_agg`, `try_cast_to_input_check`, `regexp_extract_to_regexp_match`,
`create_or_replace_table_to_drop_create`, `expand_star_exclude` for the ingest relations, and the three
appendix modifications above) all 51 files render under strict mode and run on PostgreSQL
with no execution error. Row counts equal DuckDB's for every table after the historical
load and after incrementals 2 and 3. `DImessages` is 25 rows short at every batch because the
script does not write the initialization-phase (batch 0) validation messages that the DuckDB
run does; per-message counts for batches 1 to 3 are otherwise identical.

CedarDB runs the same candidate output and stops at three engine limits:

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `TO_CHAR(date, 'YYYYMMDD')` (rendering of `strftime`) rejected: `unsupported argument types (date, unknown) in call to to_char` | `historical/dim_company`, `incremental/dim_customer`, `incremental/dim_account`; probably also `historical/dim_customer` and `historical/dim_account`, whose failing statement fails earlier | Silent | New: `strftime_to_date_parts` |
| `TO_TIMESTAMP(text, 'YYYYMMDD')` rejected | `ingest/finwire`, `historical/dim_security`, `historical/financial` | Silent | New: `to_timestamp_text_to_cast` |
| `ARRAY_AGG` as a window function (what `ignore_nulls_to_array_agg` emits) rejected | `historical/dim_customer`, `historical/dim_account` | Silent | New: `ignore_nulls_to_running_group_max` |

`DimCustomer`, `DimAccount`, `DimCompany`, `DimSecurity`, `Financial`, and therefore the
facts that join them, stay empty on CedarDB until those three are closed. `MERGE` makes
CedarDB raise an internal assertion (`ASTType::List`); the ETL does not use `MERGE`.

### Apache Doris (`doris`)

Base strict gap: 3 of 51 files, 19 messages.

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `LAST_VALUE(x IGNORE NULLS)` | `historical/dim_customer` (15), `historical/dim_account` (3) | Strict | New: see note |
| Aggregate `FILTER` the fork refuses to rewrite | `incremental/dim_trade` | Strict | Covered: `filtered_aggregates_to_conditional` (renders after applying it) |
| `CREATE OR REPLACE TABLE` | 15 ingest files | Silent | Covered: `create_or_replace_table_to_drop_create` (set `dialect="doris"`), or `update_to_rebuild` for the updates |
| `RANGE BETWEEN INTERVAL '1 year -1 day' PRECEDING` | both `fact_market_history` | Silent | Covered: `range_windows_to_self_join` |
| `CREATE TEMPORARY TABLE ... AS` fails on a single-backend cluster (`replication num is 3`) | 7 files | Cluster setting | `default_replication_num = 1` or `replication_num` in `ddl_options` |
| String column as a key column: `String Type should not be used in key column` | every table whose first column is `VARCHAR`/`STRING` | DDL | `ddl_options` layout (see strategy) |
| `UPDATE` on a table that is not UNIQUE KEY: `Only unique table could be updated` | 5 incremental files | Semantics | `update_to_rebuild`, or UNIQUE KEY merge-on-write layout |

The `IGNORE NULLS` note: the fork generator refuses to render it for Doris. Whether Doris
itself accepts `LAST_VALUE(x IGNORE NULLS)` or only the two-argument `LAST_VALUE(x, true)`
was not established here because the cluster would not start after the first run. Either
the generator gains a Doris rendering of it, or a group-based rewrite is used.

### StarRocks (`starrocks`)

Base strict gap: 6 of 51 files, 16 messages.

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `TRY_CAST` | `historical/dim_security`, `historical/financial`, audit `load_audit`, `dvalues_not_stored` (8) | Strict | New: `try_cast_to_cast` (StarRocks `CAST` returns NULL on a bad value; `DimSecurity` matched DuckDB when run through the lenient render) |
| `NULLS LAST` in a window function (`MAX`, `MIN`, `ARG_MAX`, `ARG_MIN`) | both `fact_market_history` (8) | Strict | New: `drop_window_nulls_ordering` (the ordering column is never NULL) |
| `CREATE OR REPLACE TABLE` rejected | 15 ingest files | Silent | Covered: `create_or_replace_table_to_drop_create` |
| `RANGE BETWEEN INTERVAL ... PRECEDING` | both `fact_market_history` | Silent | Covered: `range_windows_to_self_join` |
| `UPDATE <table> AS alias` | `incremental/dim_trade`, `incremental/fact_watches` | Silent | `update_to_rebuild`, or New: `update_alias_removal` |
| Derived table without alias | appendix validation | Silent | Covered: `add_derived_table_aliases` |
| Correlated column in an aggregate `FILTER` | audit | Silent | Covered: `aggregate_correlated_scalar_subqueries`, `decorrelate_aggregate_scalar_subqueries` |

`LAST_VALUE(x IGNORE NULLS)` renders and runs natively, and the PRIMARY KEY tables took
`UPDATE ... WHERE` and `UPDATE ... FROM` without error. With those and the DuckDB-matching
counts for `DimCustomer`, `DimAccount` and `Prospect`, StarRocks needs only the five
rewrites above. `DimTrade`, `FactHoldings` (which reads `DimTrade`) and `FactMarketHistory`
stayed empty because of the alias `UPDATE`, the range frame and the missing rewrites.

### Trino (`trino`)

Base strict gap: 0 of 51 files. Every gap below is silent.

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `SELECT * EXCLUDE (x)` rendered as `* EXCEPT (x)`, a syntax error | 14 ingest files | Silent | Covered: `expand_star_exclude` |
| `CREATE TEMPORARY TABLE` | 7 files: `historical/fact_market_history`, and `incremental/` `dim_customer`, `dim_account`, `prospect`, `dim_trade`, `fact_watches`, `fact_market_history` | Silent | New: `temporary_table_to_table` |
| `UPDATE t AS alias ... FROM`; `UPDATE ... FROM` | `incremental/dim_trade`, `fact_watches`, `prospect` (3 statements) | Silent | Covered: `update_to_rebuild`; or New: `update_from_to_merge` (Iceberg `MERGE` works) |
| Row updates on the memory connector (`This connector does not support modifying table rows`) | `incremental/dim_customer`, `dim_account` | Connector | use Iceberg |
| `RANGE BETWEEN INTERVAL '1 year -1 day' PRECEDING` (`Unknown type: interval`) | both `fact_market_history` | Silent | `range_windows_to_self_join` exists, but its output is rejected by Trino (`mismatched input '1'`); needs a Trino rendering of the interval arithmetic |
| `CAST('2014-04-21T08:41:01' AS TIMESTAMP)` fails (DuckDB accepts the `T`) | `ingest/customer_mgmt` | Silent | New: `timestamp_text_iso_cast` |
| `CURRENT_TIMESTAMP` is `timestamp with time zone`; `INSERT` into `DImessages` rejected | appendix validation, visibility 1 and 2 | Silent | New audit modification: `statement_timestamp_naive` |
| `date = varchar(10)` comparison | audit | Silent | New audit modification: `cast_compared_dates` |
| `boolean = integer` | validation, audit | Silent | Covered: `flag_comparisons_to_boolean` |
| Memory connector: `CREATE OR REPLACE TABLE` refused (`does not support replacing tables`) | 15 ingest files (observed on `ingest/customer_mgmt`) | Connector | use Iceberg |

On Iceberg with `update_to_rebuild`, `expand_star_exclude` and the appendix boolean
modification, `DimAccount`, `DimCustomer`, `DimTrade`, `FactWatches` and `Prospect` match
DuckDB after all three batches. Everything else listed above except the interval frame and
the timestamp comparisons is closed by that set.

### Presto (`presto`)

Base strict gap: 0 of 51 files. Presto shares the silent gaps that were observed on it and
on Trino (temporary tables, aliased and `FROM` updates, interval frames
(`Unknown type: INTERVAL`), `CREATE OR REPLACE TABLE`, `boolean = integer`,
`CURRENT_TIMESTAMP` with time zone). The `* EXCEPT` rendering is emitted for Presto too but
was masked by the earlier `CREATE OR REPLACE TABLE` failure, so it is unconfirmed. Presto
adds:

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `INSERT ... SELECT` needs the exact column type: `varchar` into `varchar(n)`, `timestamp with time zone` into `timestamp`, `decimal(38,2)` into `decimal(15,2)`, `integer` into `decimal(6,0)` | 8 ingest files (`dim_date`, `dim_time`, `industry`, `status_type`, `tax_rate`, `trade_type`, `dim_broker`, `finwire`), historical `dim_company`, `dim_security`, `dim_customer`, `dim_account`, `prospect`, `dim_trade`, `fact_cash_balances`, the incremental counterparts, and every `DImessages` insert | Silent | New: `insert_select_cast_to_target` |
| `INSERT ... VALUES` of an integer into `smallint` rejected | harness literals | n/a | none needed |
| Memory connector: no `NOT NULL` columns | schema | Connector | use Iceberg or drop `NOT NULL` |

### LakeSail (`spark`)

Base strict gap: 0 of 51 files. Sail runs on DataFusion, so most gaps are the ones the
DataFusion profile already closes.

| Construct | Files | Kind | Closed by |
|---|---|---|---|
| `* EXCLUDE (x)` rendered as `* EXCEPT (x)` | 14 ingest files | Silent | Covered: `expand_star_exclude` |
| `WITH ... INSERT INTO` (CTE before `INSERT`) rejected by Sail's parser | at least 11 transform files (historical `dim_company`, `dim_security`, `financial`, `dim_customer`, `dim_account`, `prospect`, `dim_trade`, `fact_cash_balances`, `fact_watches`; incremental `dim_trade`, `fact_cash_balances`) | Silent | New: `insert_cte_inside_query` |
| `UPDATE` (`CommandNode::Update`) | 5 incremental files | Engine | Covered: `update_to_rebuild` |
| `UPDATE ... FROM` | 3 statements | Engine | same |
| `Schema contains duplicate unqualified field name` | `historical/fact_market_history`, `incremental/dim_trade`, `fact_watches`, `prospect` | Silent | Covered: `deduplicate_output_aliases` |
| `CAST('' AS BIGINT)` raises where Spark returns NULL | `dim_customer` (historical and incremental) | Silent | New: `try_cast_empty_to_null` |
| `CREATE TEMPORARY VIEW` followed by `DROP TABLE` of the same name | 7 files | Silent | New: `drop_temporary_view` |
| `boolean = integer` | validation, audit | Silent | Covered: `flag_comparisons_to_boolean` |
| Parsing `'00:00:00'` as a timestamp (the `TIME` column stored as string) | `ingest/dim_time` | Silent | New: a named rewrite or loader type change, scoped in the LakeSail delivery |

## Write probes and strategies

Cases ran on tables created without keys unless noted. "ok" means the result matched the
expected rows.

### PostgreSQL and CedarDB

| Case | PostgreSQL 18.6 | CedarDB |
|---|---|---|
| `INSERT` values, select, CTE | ok | ok |
| `UPDATE` simple, `IN (subquery)` with scalar subquery in `SET`, `UPDATE ... FROM`, aliased `UPDATE ... FROM` | ok | ok |
| `DELETE` predicate, `IN (subquery)`, all rows | ok | ok |
| `MERGE` | ok | internal assertion failure |
| `CREATE OR REPLACE TABLE` | rejected | rejected |
| `CTAS`, temporary table, temporary view, view, `TRUNCATE`, rename | ok | ok |
| Two-table transaction commit, rollback, update plus insert then rollback | ok | ok |

**Strategy (both): `update_insert_transaction`**, exactly as DuckDB: close the old row with
`UPDATE`, insert the new version, wrap the step in `BEGIN`/`COMMIT`. No shadow table is
needed. Avoid `MERGE` on CedarDB. Replace `CREATE OR REPLACE TABLE` with
`create_or_replace_table_to_drop_create` and keep ingest relations as ordinary tables.

### Doris and StarRocks

| Case | Doris, DUPLICATE KEY | Doris, UNIQUE KEY (merge-on-write) | StarRocks, DUPLICATE KEY | StarRocks, PRIMARY KEY |
|---|---|---|---|---|
| `INSERT` values, select, CTE | ok | not probed (see [Limits](#limits)) | ok | ok |
| `UPDATE` | `Only unique table could be updated` | not probed | `table does not support update` | ok (simple, `FROM`, scalar subquery) |
| `UPDATE t AS alias` | same error | not probed | syntax error | syntax error |
| `DELETE` predicate | ok | not probed | ok | ok |
| `DELETE ... IN (subquery)` | rejected | not probed | rejected | ok |
| `DELETE` without `WHERE` | rejected (`delete command must contain filter`) | not probed | rejected | rejected |
| `MERGE` | `merge into command only support MOW unique key olapTable` | engine states support on MoW unique tables | syntax error | syntax error |
| `CREATE OR REPLACE TABLE` | syntax error | syntax error | syntax error | syntax error |
| `CTAS` | fails until `default_replication_num = 1` | same | ok | ok |
| Temporary table | same failure as `CTAS` | same | ok (`CTAS`) | ok (`CTAS`) |
| Temporary view | syntax error | syntax error | syntax error | syntax error |
| `TRUNCATE`, view | ok | ok | ok | ok |
| `ALTER TABLE ... RENAME` | not established (`CTAS` in the probe failed first) | not probed | syntax error for `RENAME TO` | syntax error for `RENAME TO` |
| `BEGIN`, two-table `INSERT`, `COMMIT` | `Only one table can be inserted in one transaction` | same | ok | ok |
| `BEGIN`, `INSERT`, `ROLLBACK` | ok | not probed | ok | ok |
| `UPDATE` then `INSERT` in one transaction | `UPDATE` refused on duplicate-key | not probed | `UPDATE` refused on duplicate-key | `NOT allowed to read or write tables that have been subjected to DML operations before` |

Inside an open Doris transaction only `INSERT`, `UPDATE`, `DELETE`, `COMMIT` and `ROLLBACK`
are accepted.

**Strategy (both): `shadow_swap`.** Neither engine can close and reinsert a row in one
atomic multi-table step, and `UPDATE` needs a special key model plus a non-aliased
statement. Run every incremental step against `<table>__shadow` clones, built by
`update_to_rebuild` (or `INSERT ... SELECT` for append-only facts), then publish with the
engine's atomic swap: `ALTER TABLE <a> REPLACE WITH TABLE <b>` on Doris and
`ALTER TABLE <a> SWAP WITH <b>` on StarRocks. Both swap statements are taken from the
vendor documentation; neither was run here. `DIMessages` is append-only
(`SHARED_APPEND_TABLE`) and stays out of the swap. Layout clauses go in the profile's
`ddl_options`: `DUPLICATE KEY` on a non-string column for append tables, `replication_num = 1`, `VARCHAR(n)`
for string columns that become keys, and `TIME` stored as `VARCHAR`. If the fork later
prefers in-place `UPDATE` on StarRocks, the PRIMARY KEY layout is verified for `DimCustomer`,
`DimAccount` and `Prospect`; the aliased `UPDATE` in `DimTrade` and `FactWatches` would still
need `update_alias_removal`.

### Trino and Presto

| Case | Trino memory | Trino Iceberg (`TESTING_FILE_METASTORE`) | Presto memory | Presto Iceberg (Hadoop catalog) | Presto Hive (file metastore) |
|---|---|---|---|---|---|
| `INSERT` values, select, CTE | ok | ok | ok | ok | ok |
| `UPDATE` simple | `does not support modifying table rows` | ok | `does not support update` | ok | `does not support update` |
| `UPDATE` with `IN (subquery)` and scalar subquery in `SET` | same | ok | same | `expression translator ... Subquery` not implemented | same |
| `UPDATE ... FROM`, `UPDATE t AS a` | syntax error | syntax error | syntax error | syntax error | syntax error |
| `DELETE` predicate and `IN (subquery)` | not supported | ok | not supported | ok | whole-partition only |
| `DELETE` all rows | not supported | ok | not supported | ok | ok |
| `MERGE` | not supported | ok | not supported | ok | not supported |
| `CREATE OR REPLACE TABLE` | `does not support replacing tables` | ok | syntax error | syntax error | syntax error |
| `CTAS` | ok | ok | ok | ok | ok |
| View | ok | ok | ok | `does not support creating views` | ok |
| Temporary table or view | syntax error | syntax error | syntax error | syntax error | syntax error |
| `TRUNCATE` | ok | ok | not supported | ok | not supported |
| `ALTER TABLE ... RENAME TO` | ok | ok | ok | `Cannot rename Hadoop tables` | access denied |
| Two-table `INSERT` in one transaction | `Catalog only supports writes using autocommit` | same | accepted | not probed | not probed |
| Rollback of an `INSERT` | not supported (same error) | not supported (same error) | does **not** undo the insert | not probed | not probed |

The Trino Delta Lake connector with a file metastore refused all writes (`Writes are not
enabled on the file filesystem`), and the Trino Hive connector with a file metastore refused
transactional tables (`FileHiveMetastore does not support ACID tables`). Neither is a
writable option without an object store or a Hive metastore service.

**Connector: Iceberg** on both engines. It is the only connector that ran row `UPDATE`,
`DELETE` and `MERGE`, and on Trino it also runs `CREATE OR REPLACE TABLE`, which makes
`update_to_rebuild` valid. No connector gives a multi-statement transaction, so neither
engine can use `update_insert_transaction`.

**Trino strategy: `shadow_swap` over Iceberg.** Rebuild each updated dimension with
`update_to_rebuild` into `<table>__shadow` and publish with `ALTER TABLE ... RENAME TO`,
which works on the Iceberg connector. The alternative `update_from_to_merge` would update
in place, one Iceberg snapshot per statement, if that rewrite is built.

**Presto strategy: unresolved.** No catalog probed gives both row updates and an atomic
publish: the memory connector renames but cannot update, Iceberg updates (simple form only;
the dimensions' subquery `UPDATE` is not implemented) but refuses `RENAME` on the Hadoop
catalog and has no views, and Hive refuses `RENAME` under its default security and updates
no rows. Presto stays unadmitted until a connector is chosen; candidates not tested here are
Hive with `hive.security=allow-all` plus `RENAME`, and Iceberg with a Hive or REST catalog.
`DELETE ... IN (subquery)` plus `INSERT` on Iceberg would work but is not atomic across the
two statements.

### LakeSail

| Case | parquet | Delta | Iceberg |
|---|---|---|---|
| `INSERT` values, select, CTE | ok | ok | ok |
| `UPDATE` (`CommandNode::Update`) | not implemented | not implemented | not implemented |
| `UPDATE ... FROM` | syntax error | syntax error | syntax error |
| `DELETE` predicate | not implemented for parquet | ok | requires `write.delete.mode=merge-on-read` |
| `DELETE ... IN (subquery)` | not implemented | `Physical plan does not support logical expression` | requires merge-on-read mode |
| `MERGE` | not implemented | ok | requires merge-on-read mode |
| `CREATE OR REPLACE TABLE`, `CTAS`, temporary table, temporary view, view | ok | ok | ok |
| `TRUNCATE` | syntax error | syntax error | syntax error |
| `ALTER TABLE ... RENAME` | not supported | not supported | not supported |
| `BEGIN` | syntax error | syntax error | syntax error |

**Strategy: `shadow_swap` by rebuild.** `UPDATE` does not exist, so every updated
dimension is rebuilt with `update_to_rebuild` (`CREATE OR REPLACE TABLE ... AS SELECT`, as the
DataFusion and ClickHouse profiles do) and the swap is the rebuild itself, because the
table replace is one statement. Use Delta tables for anything that needs `DELETE` or `MERGE`.

## Memory feasibility at SF3

Heavy-work budget: 8 GiB (`make heavy-status`), one container at a time. SF3 raw staging is
269 MB; the largest inputs are `DailyMarket` (72 MB, about 1.3 million rows if rows are the
~57 bytes they are at SF0.01), `WatchHistory` (40 MB), `Trade` (37 MB), `CashTransaction`
(32 MB), `TradeHistory` (31 MB) and `CustomerMgmt.xml` (9 MB, parsed client-side). Batches 2
and 3 add 3.4 MB each. The SF0.01 downsample is 16 MB, so SF3 is roughly 150 to 300 times
larger per input.

Observed container memory at SF0.01 (`mocker stats`, two samples per engine; a sample is
instantaneous, not a peak):

| Engine | Container limit | Observed | SF3 estimate [INFERENCE] | Fits the 8 GiB budget |
|---|---|---|---|---|
| PostgreSQL | 3 GiB | 0.19 to 0.59 GiB | 1 to 2 GiB with default `shared_buffers` and spilling windows | yes |
| CedarDB | 4 GiB (compose: 8 GiB) | 0.21 to 0.54 GiB | 1 to 3 GiB | yes, at the compose 8 GiB |
| Doris | 6 GiB (BE `mem_limit` 4400m, FE heap 512m) | not measured | BE limit 4.4 GiB covers the 1.3 million row window query only if it spills | tight; run at 6 GiB |
| StarRocks | 8 GiB | 0.55 to 0.98 GiB | below 8 GiB; the 6 GiB trial lost its connection while loading `DailyMarketRaw` | only at 8 GiB, which is the whole budget |
| Trino | 6 GiB, heap 3 GiB | 1.25 to 2.24 GiB | heap 3 GiB is enough for one 1.3 million row window if it does not broadcast | yes, with the heap cap |
| Presto | 4 GiB, heap 2.5 GiB | 1.1 to 1.8 GiB | the compose file's 4 GiB heap in a 6 GiB container is the safer setting for the market-history window | yes at 6 GiB |
| LakeSail | 6 GiB | 0.5 to 0.85 GiB | 1 to 2 GiB | yes |

Trino's stock `jvm.config` sets the heap to 80% of RAM at start. A 5 GiB container stopped
answering after a run; a 6 GiB container with the heap capped at 50% did not, so the cap
above is required. Presto died of `OutOfMemoryError` at a 3 GiB heap while loading
`DimDate` and `DimTime` with 500-row `INSERT` statements; with 100-row statements it
completed at a 2.5 GiB heap. A host memory-pressure breach also stopped one Presto run
(`heavy-run` exit 79); that run was repeated after the host settled, with nothing bypassed.

## Consolidated fork gap list

One fork release should carry these. "Existing" rewrites only need wiring into the profile
(and, for appendix changes, owner approval as audit modifications).

### Existing rewrites to wire into profiles

| Rewrite | Engines | Evidence |
|---|---|---|
| `expand_star_exclude` | PostgreSQL, CedarDB, Trino, Presto, LakeSail (and Doris, StarRocks to confirm) | 14 ingest files; ran on PostgreSQL and Trino |
| `regexp_extract_to_regexp_match` | PostgreSQL, CedarDB | 15 ingest files; ran |
| `create_or_replace_table_to_drop_create` | PostgreSQL, CedarDB, Presto, Doris, StarRocks | 15 ingest files; ran on PostgreSQL |
| `ignore_nulls_to_array_agg` | PostgreSQL | 2 files; ran, `DimCustomer`/`DimAccount` match |
| `arg_extremes_to_array_agg`, `range_windows_to_self_join` | PostgreSQL (verified); Doris, StarRocks (apply to the interval frame) | 4 files; verified on PostgreSQL |
| `try_cast_to_input_check` | PostgreSQL, CedarDB (if `pg_input_is_valid` exists) | 4 files; ran on PostgreSQL |
| `update_to_rebuild` | Trino/Iceberg (verified), Presto, LakeSail, Doris, StarRocks | 5 files |
| `filtered_aggregates_to_conditional` | Doris | `incremental/dim_trade` renders |
| `deduplicate_output_aliases` | LakeSail | 4 files |
| `add_derived_table_aliases` | StarRocks | appendix validation |
| `flag_comparisons_to_boolean`, `type_union_null_batch_column`, `cast_message_data_to_bigint` | PostgreSQL, CedarDB; the first also Trino, Presto, LakeSail | validation, audit |
| `aggregate_correlated_scalar_subqueries`, `decorrelate_aggregate_scalar_subqueries` | StarRocks, Doris (audit) | audit |

### New rewrites to build

| Proposed name | Engine | Replaces | Files |
|---|---|---|---|
| `strftime_to_date_parts` | CedarDB | `TO_CHAR(date, 'YYYYMMDD')` | 3 to 5 |
| `to_timestamp_text_to_cast` | CedarDB | `TO_TIMESTAMP(text, fmt)` | 3 |
| `ignore_nulls_to_running_group_max` | CedarDB; Doris if it lacks native `IGNORE NULLS` | `LAST_VALUE(x IGNORE NULLS)` without `ARRAY_AGG` windows | 2 |
| `temporary_table_to_table` | Trino, Presto | `CREATE TEMPORARY TABLE` plus final `DROP` | 7 |
| `update_from_to_merge` | Trino/Iceberg (optional) | `UPDATE ... FROM` | 3 statements |
| `timestamp_text_iso_cast` | Trino | `CAST(text AS TIMESTAMP)` with a `T` separator | 1 |
| `insert_select_cast_to_target` | Presto | `INSERT ... SELECT` into narrower or differently scaled types | about 20 |
| `try_cast_to_cast` | StarRocks (and Doris to verify) | `TRY_CAST` | 4 |
| `drop_window_nulls_ordering` | StarRocks | `NULLS LAST` in a window | 2 |
| `update_alias_removal` | StarRocks, Doris | `UPDATE t AS alias` | 2 |
| `insert_cte_inside_query` | LakeSail | `WITH ... INSERT` | 11 |
| `try_cast_empty_to_null` | LakeSail | `CAST('' AS BIGINT)` | 2 |
| `drop_temporary_view` | LakeSail | `DROP TABLE` after `CREATE TEMPORARY VIEW` | 7 |
| fix to `range_windows_to_self_join` | Trino, Presto | interval arithmetic rejected on both | 2 |
| `statement_timestamp_naive` (audit modification) | Trino, Presto | `CURRENT_TIMESTAMP` type in `DImessages` inserts | appendix |
| `cast_compared_dates` (audit modification) | Trino | `date = varchar` | audit |

DDL layout (Doris and StarRocks key model, `replication_num`, `VARCHAR` keys, `TIME` as
`VARCHAR`) belongs in `ddl_options` and the `Phase.DDL_OPTIMIZE` registry, not the fork.

## Strict-mode findings

- `raise_unsupported` raised nothing for Trino, Presto and Spark although `* EXCLUDE` is
  emitted as `* EXCEPT` (14 files) and `CREATE OR REPLACE TABLE` is emitted verbatim (15
  files); Trino and Presto also get `CREATE TEMPORARY TABLE` verbatim (7 files). The
  engines rejected these statements (Trino and Sail rejected `* EXCEPT`; every engine except
  Trino/Iceberg and Sail rejected `CREATE OR REPLACE TABLE`). The same text is emitted for
  Doris and StarRocks, which raised only for the constructs in their tables above.
- On PostgreSQL, combining `create_or_replace_table_to_drop_create` with the translator
  printed the unsupported message for `SELECT * EXCEPT (…)` but did not raise it for the
  rewritten statements, so a strict render passed while still containing that text. Apply
  `expand_star_exclude` before `create_or_replace_table_to_drop_create`.
- A strict render passing is not evidence an engine runs the statement. On PostgreSQL
  strict mode named 3 construct classes (`EXCEPT`, `TRY_CAST`, `IGNORE NULLS`); execution
  found 6 more silent classes (`ARG_MAX`, `CREATE OR REPLACE TABLE`, `REGEXP_EXTRACT`,
  `boolean = integer`, `UNION` type, `MessageData` comparison).

## Limits

- The Doris cluster started once and produced the results above; every later start hung
  during frontend election (the health check never passed in 600 or 900 seconds). The Doris
  UNIQUE KEY probe columns are therefore blank, the Doris pipeline run is incomplete, and
  that first run used a layout that put string columns in key columns and a replication
  factor of 3.
  Doris's key-model requirement for `UPDATE` and the `MERGE` restriction are confirmed by
  the engine's own error messages; the atomic swap statement is from documentation.
- The StarRocks and Doris swap statements, Doris `IGNORE NULLS` behaviour and CedarDB
  behaviour on versions other than the pinned image were not tested.
- Presto Hive and Iceberg probes used the file metastore and Hadoop catalog; a Hive
  metastore service could change the Hive row.
- Row-count equality is a necessary check only; column values and audit results were not
  compared.
- The SF3 memory figures are extrapolations from SF0.01 samples and engine configuration,
  not measurements.
- Everything ran on an Apple Silicon host under memory pressure; timings were not
  recorded and are not comparable.
