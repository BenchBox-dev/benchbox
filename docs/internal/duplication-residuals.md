---
title: Duplication Residuals
status: living-document
owner: Joe Harris
last_reviewed: 2026-12-08
---

# Duplication Residuals

This document catalogues duplicate-code clusters surfaced by
`pylint --disable=all --enable=duplicate-code --min-similarity-lines=15 benchbox/`
that have been **intentionally left unconsolidated**, along with the rationale.
New clusters should be added here only after confirming that extraction would
collapse meaningful platform differences or require cross-boundary refactors
owned by separate work.

## Snapshot (2026-12-08)

The two metrics below measure different things and are not interchangeable.
AST counts duplicated function-body lines; pylint counts duplicated
line-span pairs between two files.

- **Measured tree**: origin/develop `e7a89ebde4d9f1e0ea705b3ade89627416b3816d`.
- **Toolchain**: CPython 3.12.15, pylint 4.1.5 (parser library 4.4.0), run through
  `uvx` so no dependency is added.

| Metric | Command | Scope | Unit | Result |
|---|---|---|---|---|
| AST clone detection | `make duplicate-check-verbose` (`scripts/check_duplicate_code.py`, `min_lines = 10`) | `benchbox/` functions of 10+ lines | duplicated function-body lines | 1,758 lines, 91 groups, 104 duplicate instances (ceiling 8,073) |
| pylint R0801 | `uvx --python 3.12.15 --from pylint==4.1.5 pylint --disable=all --enable=duplicate-code --min-similarity-lines=15 benchbox/` | all of `benchbox/` | pairs of files with 15+ similar lines | 40 pairs, largest 99 lines |

Earlier snapshots, for orientation only (different tree states, same units):

| Snapshot | AST duplicated lines (groups) | pylint cluster pairs | Largest pylint pair |
|---|---|---|---|
| w1 baseline | not recorded | ~110 | 632 lines (lakesail_df ↔ pyspark_df) |
| w6 (post-w5) | not recorded | 102 | 334 lines (lakesail_df ↔ pyspark_df) |
| origin/develop `e923bd7973` | 1,818 (94) | not recorded | not recorded |
| 2026-12-05 `89c92a7953dd461965162cd9806e520c0d445c70` | 1,767 (91) | 55 | 99 lines (`core/dataframe/context.py` ↔ `expression_family.py`) |

The measured tree meets the original stretch goal of at most 50 pylint pairs.
The largest is still the DataFrame signature mirror. Sizes use the line span
in the first listed file. Pylint attributes all 40 messages to
`benchbox/validation/__init__.py:1`; each message names the two actual files.

### Reproducing the inventory

There is no committed inventory file. Regenerate it with:

```bash
make duplicate-check-verbose
uv run -- python scripts/check_duplicate_code.py --json --top-n 1000
uvx --python 3.12.15 --from pylint==4.1.5 pylint --disable=all --enable=duplicate-code \
  --min-similarity-lines=15 benchbox/
```

The pylint run takes several minutes on the full package. Record the tool
version, the command, the commit SHA, and the unit next to every number so the
two metrics stay separate.

### Remaining clusters by disposition

1. **Open follow-ups with a concrete extraction target**: none from R-01 to
   R-10. The extraction candidates are in "Classified Clusters".
2. **Accepted residuals**: R-01, R-03, R-05, R-10, the R-08 lock and
   `OperationResult` leftovers, the R-09 abstract-signature mirror, and the
   `core/benchmark_mixins.py` ↔ `presto_trino_adapter_base.py` pair that the
   R-02 extraction exposed.
3. **Resolved since the last review**: R-02, R-04, R-07, and the R-09
   behavior pairs.
4. **Classified from the unreviewed backlog**: C-01 to C-13, see
   "Classified Clusters".

## Consolidation Log

| Cluster | Status | Helper | Commit |
|---|---|---|---|
| Azure fabric_spark ↔ synapse_spark credential/token (73 lines) | Partially consolidated | `benchbox/platforms/azure/_credentials.py` (`AzureTokenProvider`) | `68b0e1556` |
| GCP dataproc ↔ dataproc_serverless GCS path parsing (13 lines) | Consolidated | `benchbox/platforms/gcp/_gcs_path.py` (`parse_gcs_staging_dir`) | `3bc58b473` |
| Platforms base models ↔ core results models (97 lines) | Consolidated | `benchbox/platforms/base/models.py` re-exports from `benchbox/core/results/models.py` | `af5ab0623` |
| DataFrame expression/pandas family result dicts (4 sites) | Consolidated | `benchbox/platforms/dataframe/_result_helpers.py` | `610c5a02a` |
| .tbl compression consistency check (ssb + tpcdi) | Consolidated | `benchbox/utils/file_format.py::validate_tbl_compression_consistency` | `d46f8fea8` |
| Spark query-plan capture (lakesail + spark) | Consolidated | `benchbox/platforms/_spark_helpers.py::get_spark_query_plan` | `97efc8d58` |
| TPC-H ↔ TPC-DS ↔ Data Vault `Table` CREATE TABLE logic (75 lines × 3) | Consolidated | `benchbox/core/schema_primitives.py::BaseSchemaTable` | `eef4b362b` |
| Azure fabric_spark ↔ synapse_spark `_execute_statement`/`_wait_for_statement` (73 lines) | Consolidated | `benchbox/platforms/azure/_livy_mixin.py::LivyStatementMixin` | `f47a1855c` |
| Presto ↔ Trino `_escape_insert_value`/`_is_date_value`/`_normalize_existing_files` (21 lines) | Consolidated | `benchbox/platforms/presto_trino_utils.py` module helpers | `36c2e6d09` |
| Presto ↔ Trino `_load_file_batches` (30 lines) | Consolidated | `benchbox/platforms/presto_trino_utils.py::load_file_batches` | `aa14511a6` |
| Presto ↔ Trino `_resolve_data_files` (12 lines) | Consolidated | `benchbox/platforms/presto_trino_utils.py::resolve_data_files` | `d5cf543a2` |
| TPC-H ↔ TPC-DS concurrent executor + metrics (77 lines) | Consolidated | `benchbox/core/throughput/runner.py::StreamRunner` | `75e178fc6` |

## Deferred Residuals

### R-01: Databend ↔ Databricks `apply_platform_optimizations` dispatch

- **Pattern**: TODO originally flagged this as a ~20-line cluster around
  `apply_unified_tuning` → `apply_platform_optimizations` / `apply_table_tunings`
  dispatch.
- **Reality at 15-line threshold**: No direct Databend↔Databricks match. The
  dispatch bodies are 10-12 lines and diverge in intent: Databend logs
  "pre-optimized for analytics" (no-op informational), Databricks logs "stored
  for Spark session and Delta Lake management" (placeholder for future
  session-level config). The engines share no optimization semantics.
- **Rationale**: Extracting a shared base method would collapse a meaningful
  distinction (one platform genuinely has nothing to apply, the other defers
  to session config). Per anti-pattern in the source TODO: *"DO NOT extract an
  abstraction that collapses meaningful platform differences - false DRY hurts
  more than duplication."*
- **Status**: Deferred; no action recommended.

### R-02: Query row-count validation and logging wrapper - RESOLVED

- **Pattern**: the `QueryValidator().validate_query_result(...)` call followed
  by the `warning_message` / `FAILED` / `PASSED` verbose-log ladder.
- **Resolution**: `ResultCaptureMixin._validate_row_count_and_log(benchmark_type,
  query_id, actual_row_count, scale_factor, stream_id)` in
  `benchbox/platforms/base/result_capture.py` runs the validator, logs the
  ladder and returns the `ValidationResult`. It is excluded from the query
  timer, so callers no longer wrap the ladder in `outside_query_timer()`.
  Migrated: databricks, presto_trino_adapter_base, databend, firebolt, sqlite,
  duckdb, datafusion, bigquery, snowflake, redshift, `spark_execution_mixin`,
  `core/benchmark_mixins.py` and the ClickHouse workload mixin (which already
  had a private copy of the same helper). All 12 measured pylint pairs are gone.
- **Left separate**: `athena.py`, `azure_synapse.py` and
  `base/sql_execution.py` validate without logging, and
  `databricks/dataframe_adapter.py` logs the warning and `FAILED` rungs but
  not `PASSED`; routing them through the helper would add log output.
- **Remaining pair**: pylint now reports `core/benchmark_mixins.py` ↔
  `presto_trino_adapter_base.py` (23 lines) because the rest of their
  `execute_query` bodies were hidden by the old ladder difference. Presto
  keeps its own timing-ledger loop.
- **Status**: Resolved.

### R-03: LakeSail ↔ PySpark DataFrame family (thin subclass residual)

- **Pattern**: LakeSail uses the shared PySpark DataFrame family through the
  approximately 159-line `LakeSailDataFrameAdapter` subclass in
  `benchbox/platforms/dataframe/lakesail_df.py`; it is not a 632-line
  independent implementation of the Spark DSL.
- **Rationale**: LakeSail is a drop-in PySpark replacement; the API surface
  deliberately mirrors PySpark, and consolidation would require building a
  shared module that both families import from - which reintroduces a
  single-point-of-failure for dialect-compatible code paths that the two
  implementations are designed to exercise independently.
- **Evidence (2026-12-05)**: pylint reports no pair between `lakesail_df.py`
  and `pyspark_df.py`.
- **Status**: Accepted; intrinsic to the PySpark-compat design.

### R-04: Presto ↔ Trino adapter - RESOLVED

- **Pattern**: Presto and Trino share ancestry; connection and SQL dialect
  paths were near-identical (78 lines).
- **Resolution**: both adapters subclass
  `benchbox/platforms/presto_trino_adapter_base.py::PrestoTrinoAdapterBase`
  (922 lines) with helpers in `presto_trino_utils.py` and
  `presto_trino_bulk.py`. `presto.py` (193 lines) and `trino.py` (206 lines)
  keep only connection parameters, `drop_database`,
  `generate_tuning_clause`, and `apply_table_tunings`.
- **Evidence (2026-12-05)**: pylint reports no pair between `presto.py` and
  `trino.py`. The only pairs involving `presto_trino_adapter_base.py` are the
  R-02 validation ladder.
- **Status**: Resolved. The per-platform methods that remain differ by SQL
  syntax and driver behavior and stay separate.

### R-05: TPC-H ↔ TPC-H skew (52 lines)

- **Pattern**: the public wrapper in `benchbox/tpch.py` and
  `benchbox/tpch_skew.py` share the `get_query` argument validation and
  delegation scaffolding. The earlier 108-line figure covered more of the
  generator scaffolding; pylint on 2026-12-05 reports a single 52-line pair
  (`tpch.py` 30-82 ↔ `tpch_skew.py` 38-85).
- **Rationale**: TPC-H skew is a research benchmark that intentionally forks
  the canonical TPC-H generator so it can evolve independently. Consolidating
  now risks entangling an experimental variant with the compliance-critical
  canonical generator.
- **Status**: Accepted; fork is intentional.

### R-06: TPC-DS ↔ TPC-H throughput test harness (77 lines) - RESOLVED

- **Pattern**: Shared concurrent-stream executor + metrics calculation inside
  `throughput_test.py` `run()` methods.
- **Resolution**: Extracted to `benchbox/core/throughput/` package
  (throughput runner extraction). `ThroughputStreamResult` /
  `ThroughputResult` base dataclasses live in `core.throughput.result`;
  `StreamRunner.execute()` and `StreamRunner.compute_metrics()` live in
  `core.throughput.runner`. Both spec modules carry backward-compat aliases
  (`TPCHThroughputStreamResult`, `TPCDSThroughputStreamResult`) and thin
  `ThroughputResult` subclasses adding their spec-specific `config` field.
  Success-rate gating is spec-local to preserve TPC-H's configurable
  `min_success_rate` and TPC-DS's 70% contract.
- **Pylint verification**: `pylint R0801` count at `--min-similarity-lines=15`
  over both throughput_test modules = **0** (was 1 cluster, 77 lines).
  Re-checked 2026-12-05: still no pair between `tpch/throughput_test.py` and
  `tpcds/throughput_test.py`; the only TPC-H ↔ TPC-DS pairs are in
  `official_benchmark.py` (see "Classified Clusters", C-07).
- **Status**: Resolved 2026-04-14.

### R-07: AI primitives ↔ metadata primitives query managers (32 lines) - RESOLVED

- **Pattern**: `AIQueryManager` and `MetadataPrimitivesQueryManager` repeated
  `_build_category_index`, `get_all_queries`, `get_queries_by_category`, and
  `get_query_categories`.
- **Resolution**: `BaseQueryCatalogMixin` in
  `benchbox/core/query_catalog_base.py` owns `get_query`, `has_variant`, the
  category index builder, and the three getters, typed through the
  `CatalogEntry` protocol (now including `category`). The AI, metadata, and
  read primitives managers inherit them; `get_query_cost_estimate` and the
  catalog loaders stay in their managers.
- **Evidence (pylint 4.1.5, `--min-similarity-lines=15`)**: the
  `ai_primitives/queries.py` 14-46 ↔ `metadata_primitives/queries.py` 14-46
  pair is gone.

### R-08: transaction_primitives ↔ write_primitives benchmark + operations (3 clusters: 101, 93, 71 lines) - RESOLVED

- **Pattern**: Both benchmark families share near-identical
  `Benchmark` and `Operations` base classes - operation registry, dispatch,
  reporting scaffolding - but with type signatures parameterized over
  benchmark-specific result/operation types.
- **Resolution**: Extracted to `benchbox/core/transactional/` package
  (transactional benchmark base extraction).
  `OperationsRegistryBase[OperationT]` lives in `core.transactional.operations_registry_base`;
  `TransactionalBenchmarkBase[ResultT]` lives in `core.transactional.benchmark_base`.
  Both spec modules retain spec-specific `execute_operation`, `setup`, `is_setup`,
  schema methods, and `OperationResult` dataclasses.  `_prepare_operation` helper
  on the base eliminates the shared `execute_operation` preamble (C1 cluster).
- **Pylint verification**: `pylint R0801` count at `--min-similarity-lines=15`
  over all four target files = **0** (was 3 clusters, 311 lines total).
- **Current residuals (2026-12-05)**: one pylint pair of 23 lines
  (`transaction_primitives/benchmark.py` 77-100 ↔ `write_primitives/benchmark.py`
  85-108, the tail of the `_pk_lock_bypass_required` compat-registry check plus
  the head of the `OperationResult` dataclass) and one AST
  group of 68 lines (`_acquire_setup_lock`, the setup-lock acquisition in each
  benchmark). The two lock bodies differ only in the lock table name
  (`transaction_primitives_setup_lock` / `write_primitives_setup_lock`). Each
  benchmark owns its own lock table and lifecycle, so the lock behavior stays
  per-benchmark; a shared helper would only parameterize the table name.
- **Status**: Resolved 2026-04-14 for the base classes; the lock and registry
  check above are accepted residuals.

### R-09: expression_family ↔ pandas_family DataFrame adapters - RESOLVED (behavior pairs)

- **Pattern**: the two family bases formerly each carried `_run_query_phase`,
  `_load_table_data`, and `_persist_results` orchestration shells, then
  three pylint pairs (43, 35, and 22 lines) for `execute_query`, the
  `load_table` prologue, and the profiled-query metric block.
- **Resolved**: both adapters inherit `BenchmarkExecutionMixin` from
  `benchbox/platforms/dataframe/benchmark_mixin.py`, which now owns
  `_resolve_load_format`, `_detect_format`, `_build_query_success_result`,
  `_build_dataframe_query_failure`, and `_measure_profiled_result`. The families
  keep the engine-specific `collect`/`compute` calls, timing branches, CSV
  dialect handling, and plan capture. Per-call result dicts still come from
  `_result_helpers.py`. None of the three pairs remains in pylint output.
- **Behavior notes**: the shared failure hook takes the caller's logger, so
  each family still logs failures under its own module logger. The
  `load_table` CSV delimiter defaults differ between the families
  (`delimiter or` versus `is not None`) and stay separate.
- **Accepted residual**: the 99-line pair between `core/dataframe/context.py`
  and `expression_family.py` duplicates the abstract method signature list,
  not behavior. The redeclaration gives each family its own `Expr`/`LazyDF`
  typing, and the `DataFrameContext` protocol keeps the cross-family
  contract.
- **Status**: Resolved for the behavior pairs; Accepted for the signature
  mirror.

### R-10: `get_normalized_result_metadata` across warehouse adapters - ACCEPTED

- **Pattern**: eight concrete adapters define `get_normalized_result_metadata`:
  `athena.py`, `bigquery.py`, `clickhouse_cloud.py`, `databricks/adapter.py`,
  `ducklake.py`, `firebolt.py`, `redshift.py`, `snowflake.py`. The base default
  is `ResultCaptureMixin.get_normalized_result_metadata`, which calls
  `build_default_normalized_result_metadata`.
- **Evidence (2026-12-05)**: neither the AST check nor pylint reports a group
  or pair for these methods. The shared scaffolding in seven of them is the
  4-line prologue (resolve `info` from `platform_info` or
  `get_platform_info`, call `build_default_normalized_result_metadata`, read
  `configuration`, read `compute_configuration`) followed by assignments to
  `platform_deployment`, `platform_cloud`, `platform_compute`, and
  `platform_storage`; that is 8-12 lines per adapter, under the 15-line
  pylint threshold.

| Adapter | Classification | Platform-specific semantics |
|---|---|---|
| `athena` | Distinct semantics | Serverless workgroup/catalog/database; region from `region` or `aws_region` |
| `bigquery` | Distinct semantics | Project and dataset; observed dataset location overrides requested location |
| `clickhouse_cloud` | Distinct semantics | Provider, region and service id parsed from the host name; canonical compute merge |
| `databricks/adapter` | Distinct semantics | Gateway-aware cache-control receipt, warehouse id from `http_path`, result-cache flag |
| `ducklake` | Not a wrapper | `super()` override adding catalog backend and storage location, and removing credential keys from `platform_raw_config`; shares no scaffolding |
| `firebolt` | Distinct semantics | Core versus cloud deployment, `execution_environment` with preserved client link |
| `redshift` | Distinct semantics | Serverless versus provisioned classification, cache-control receipt |
| `snowflake` | Distinct semantics | Account-derived deployment, gateway-aware cache control |

- **Rationale**: the section builders encode what each platform can observe
  versus only request, which differs per platform. A shared helper for the
  4-line prologue would save about 4 lines per adapter and add an indirection
  to code whose value is its explicit per-platform mapping.
- **Status**: Accepted; no extraction recommended. Revisit only if the
  prologue grows or a ninth adapter copies it.

## Classified Clusters (C-01 to C-13)

The 2026-12-05 pylint run reports 55 pairs. R-01 to R-10 account for 19
(R-02 12, R-09 4 counting the three behavior pairs and the signature mirror,
R-05 1, R-07 1, R-08 1); the other 36 pairs are classified
here, re-measured on tree `d6a40080b9` (no `benchbox/` change since
`89c92a7953`) with the same pylint command. The earlier "37 pairs" figure was
a miscount: the area table summed to 36. Sizes are pylint line spans of the
first listed file. Evidence is from reading both sites; no behavior was
changed.

Dispositions: **Accepted** keeps both copies (the pair differs in behavior or
encodes intent); **Candidate** is a behavior-preserving extraction that is
not yet scheduled, with the constraint a change must respect.

### C-01: `tpch/dataframe_queries.py` ↔ `tpchavoc/dataframe_queries/q05, q07, q08, q12` - ACCEPTED

12 pairs of 19-41 lines: q08 (8), q05 (2), q07 (1), q12 (1).

- **Pattern**: each TPC-Havoc variant restates the canonical TPC-H DataFrame
  implementation and changes one construct. A diff against the canonical
  function shows the single change per variant: q5 v5 moves the revenue
  expression into a `with_columns` before the aggregation, q7 v9 spells the
  sort as `descending=[False, False, False]`, q8 v5 (pandas) reorders the
  merges ahead of the region filter, q8 v7 starts the join chain from
  `lineitem`, q12 v10 replaces `is_in` with chained `==` / `|`.
- **Rationale**: the variants are the benchmark's test subjects. TPC-Havoc
  exists to exercise different DataFrame call sequences that must return the
  canonical result (`tpchavoc/dataframe_equivalence.py` compares them against
  the reference rows). A helper parameterized on the changed construct would
  replace the variant text with the flags that select it and remove what the
  benchmark measures. Variants with no distinct plan already delegate to the
  canonical function (`q8_v1_*`, `q8_v8_*` call the base or `v2` directly).
- **Status**: Accepted; do not unify.

### C-02: `tpchavoc` variant registries - 2 pairs - ACCEPTED, one small candidate

- `variant_sets/__init__.py` 76-100 ↔ `variants.py` 32-56 (24 lines): the
  `__all__` lists of `Q1_VARIANTS` to `Q22_VARIANTS`. Accepted: the export
  surfaces of two public modules; pylint counts them as duplicated lines
  only because the names are identical.
- `queries.py` 43-75 ↔ `variant_sets/__init__.py` 51-75 (24-32 lines): the
  `{1: Q1_VARIANTS, ...}` literal in
  `TPCHavocQueryManager._initialize_variant_generators` repeats
  `VARIANT_REGISTRY`. **Candidate**: import `VARIANT_REGISTRY` from
  `tpchavoc.variants` (already exported) and return `dict(VARIANT_REGISTRY)`
  from `_initialize_variant_generators`, then drop the 22 per-query imports
  from `queries.py`. Keep the fresh per-instance dict so mutation stays
  local.

### C-03: `core/query_plans/parsers` - 4 pairs - CANDIDATES (two behavior families)

| Pair | Lines | What repeats |
|---|---|---|
| `datafusion` ↔ `redshift` | 37 | `_build_tree` stack builder, key `indent`; the last root wins |
| `fabric_warehouse` ↔ `firebolt` | 22 | `_build_tree` stack builder, key `depth`; the last root wins |
| `clickhouse` ↔ `spark` | 28 | `_build_tree` stack builder (key `indent` / `depth`); a second root becomes a child of the first root |
| `databend` ↔ `questdb` | 24 | the `_parse_impl` skeleton (empty check, error-banner check, `_parse_lines`, `_build_raw_tree`, `_convert_raw`, `QueryPlanDAG`) |

- **Evidence**: the empty-output check and the "Failed to get query plan" /
  "Could not get query plan" check are byte-identical in `databend`, `doris`,
  `questdb`, `singlestore`, and `spark`; the indentation-stack `_build_tree`
  appears in seven parsers. Last root wins: `datafusion`, `redshift`,
  `fabric_warehouse`, `firebolt`. A second root is appended to the first:
  `clickhouse`, `spark`, and `doris` (which returns `None` instead of raising
  when there is no root). `singlestore` tracks the last node per depth and is
  a different algorithm.
- **Why the stack builders are not one function yet**: the two root policies
  differ in output when a plan has several top-level nodes, and the depth key
  differs. A shared helper must take the depth key and keep both root
  policies as separate named behaviors; a single merged policy would change
  parsed plans.
- **Candidate 1**: a `QueryPlanParser` helper for the five-site input
  preamble (same messages, same `ValueError`s).
- **Candidate 2**: a shared stack builder with the depth key and node
  converter as parameters, one function per root policy, migrating the six
  sites that raise on a missing root; `doris` (returns `None`) and
  `singlestore` stay separate.
- **Not a candidate**: the per-parser `_convert_to_logical_operator`
  methods; they map platform operators and encode the dialect.

### C-04: `simple_benchmark_mixin.py` ↔ `h2odb/benchmark.py`, `read_primitives/benchmark.py` - 2 pairs (49, 37 lines) - CANDIDATE

- **Evidence**: the per-query timing loop in `SimpleBenchmarkMixin.run_benchmark`
  (result dict, iteration records, min/max/avg/`rows_returned`) is the same
  code in `H2ODBBenchmark.run_benchmark` (49 lines) and
  `ReadPrimitivesBenchmark.run_benchmark` (37 lines). `mono_time()` is
  `perf_counter()`, so `read_primitives`' direct `time.perf_counter()` timing
  is equivalent. Differences: `h2odb` hard-codes the label
  `"H2O Database Benchmark"` and does not use the mixin; `read_primitives`
  adds `category` and `comparability` to each query record and uses
  `_get_query_safe` for `sql_text`.
- **Candidate**: extract the per-query iteration and statistics block into
  one mixin method that takes the query id and an initial record, so that
  `read_primitives` keeps its extra fields and `h2odb` either adopts the mixin
  or calls the same method. The result dict keys and the exception handling
  (every exception recorded per iteration) must not change.

### C-05: TPC-H column lists - 3 pairs (16-34 lines) - ONE CANDIDATE, TWO ACCEPTED

- `core/dataframe/data_loader.py` 1196-1230 ↔ `datavault/etl/transformer.py`
  56-95 (34 lines): the hard-coded `ImportError` fallback in
  `get_tpch_column_names()` and `DataVaultETLTransformer.TPCH_COLUMNS` both
  copy the column lists of `benchbox.core.tpch.schema.TABLES`. Verified equal
  to the schema output for all eight tables. **Candidate**: derive the
  columns from `get_tpch_column_names()` while preserving the transformer's
  table traversal order as well as each table's column order. The first
  missing file reported depends on traversal order. Keep the existing
  `ImportError` fallback in `data_loader.py` separate.
- `data_loader.py` ↔ `read_primitives/dataframe_queries.py` and
  `transformer.py` ↔ `read_primitives/dataframe_queries.py` (16 lines each):
  the 16-column `lineitem` projection tuples in the generated read-primitive
  filter specs. Accepted: the
  projection is part of the query definition and pins the expected output
  columns; deriving it from the schema would let a schema edit change a
  query's output silently.

### C-06: Schema declarations - 2 pairs - ONE CANDIDATE, ONE ACCEPTED

- `amplab/schema.py` 9-40 ↔ `h2odb/schema.py` 7-38 (23 lines): the YAML
  spec loader and `get_create_table_sql` are line-for-line identical apart
  from a `cast` around `table['name']`. The same `_load_schema_specs` loader
  exists in 16 schema modules. **Candidate**: a loader helper in
  `benchbox/core/schema_utils.py` (which already hosts
  `collect_create_table_sql`) plus one shared create-table renderer for the
  `columns`-list shape (`amplab`, `h2odb`, and the other `TABLES`-by-id
  schemas); the `nyctaxi`/`tsbs_devops` dict shape stays separate.
- `nyctaxi/schema.py` 51-103 ↔ `tsbs_devops/schema.py` 29-81 (52 lines):
  `_generate_create_table` has per-engine branches that differ:
  `toYYYYMM` versus `toYYYYMMDD` partitioning, PostgreSQL range partitions
  versus a Timescale hypertable (`tags` excluded). Both are registered
  `@compat_local` platform-specific storage-layout renderers. Accepted: a
  shared function would need a platform branch.

### C-07: `tpcds/official_benchmark.py` ↔ `tpch/official_benchmark.py` - 2 pairs (20-32 lines) - ACCEPTED

- **Evidence**: the pairs are the power-phase result handling and the
  `validate_compliance` / error-epilogue tail. The phases differ where
  the specification differs: TPC-H builds a separate refresh connection and
  rejects reuse of the query session, passes `seed` and the refresh update
  set, and checks `maintenance_result.success`; TPC-DS builds its power test
  from `connection_factory` and passes `dialect`. The identical tail is the
  `validate_compliance` body (`success`, `power_at_size > 0`,
  `throughput_at_size > 0`) and the error epilogue.
- **Rationale**: this is the compliance-critical path of each spec and the
  audit trail is already shared
  (`generate_official_benchmark_audit_trail`). Same position as R-06:
  success gating stays spec-local.
- **Status**: Accepted.

### C-08: TPC-DS table-name lists - 3 pairs (18-26 lines) - CANDIDATE

- **Pairs**: `tpcds/generator/filesystem.py` 187-213 and 214-232 ↔
  `validation/engines.py` 45-71 and 72-90, and `tpcds/constants.py` 7-31 ↔
  `filesystem.py` 187-211.
- **Evidence**: the 25 critical tables, 17 dimension tables, and fact-table
  list appear in the generator manifest `validation_metadata`
  (`filesystem.py`) and in `DataValidationEngine.BENCHMARK_EXPECTATIONS`;
  `constants.TPCDS_TABLE_NAMES` holds the 24 data tables, and `dbgen_version`
  is the 25th critical table.
- **Candidate**: add the dimension/fact lists beside `TPCDS_TABLE_NAMES` in
  `tpcds/constants.py` and build both consumers from it. `dbgen_version`
  stays an explicit addition to the critical list. No list order or content
  may change (the manifest metadata carries these lists).

### C-09: `nyctaxi/benchmark.py` ↔ `tsbs_devops/benchmark.py` - 1 pair (30 lines) - ACCEPTED (conditional)

- **Evidence**: the `_load_data` table loop (skip messages, per-table load,
  commit) repeats in both and in `SimpleBenchmarkMixin._load_data`, but the
  three copies differ in log text: the mixin logs `table_name.upper()` and
  uses `%`-style arguments, the two benchmarks log the raw name through
  f-strings. The load order and schema call differ too (`nyctaxi` builds the
  order from `taxi_types`, `tsbs_devops` uses a fixed list and
  `include_constraints=False`), and `_load_table_data` differs (`nyctaxi`
  raises `ValueError` for unknown tables, `tsbs_devops` passes
  `delimiter=","`).
- **Rationale**: unifying would change log text and error behavior, which the
  gate forbids. Reconsider only if the owner approves normalizing the log
  text; the loop body would then move into the mixin.
- **Status**: Accepted.

### C-10: `joinorder/queries.py` ↔ `joinorder_synthetic/queries.py` - 1 pair (24 lines) - CANDIDATE

- **Evidence**: `get_queries_by_complexity` and `get_queries_by_pattern`
  are identical functions of the query mapping; the synthetic manager
  differs only in where the mapping comes from (`get_all_queries()` per
  call versus the instance `_queries`).
- **Candidate**: two module-level functions taking the query mapping, used
  by both managers. Complexity thresholds (3 and 6) and the
  `movie_companies` / `movie_info` star-join test must stay as they are.

### C-11: `aws/emr_serverless_adapter.py` ↔ `aws/glue_adapter.py` - 1 pair (29 lines, also AST) - CANDIDATE

- **Evidence**: `create_schema` is identical: `get_database`, create on
  `EntityNotFoundException`, same log text, same description
  `"BenchBox benchmark database"`, same re-raise. Both adapters already
  obtain the client through `_get_glue_client`.
- **Candidate**: one Glue-catalog helper in `benchbox/platforms/aws/` that
  takes the client and database name and is called by both `create_schema`
  methods. `load_data` differs (`table_format` versus a `parquet` default)
  and stays per-adapter. The boto3 import stays lazy.

### C-12: `duckdb.py` ↔ `ducklake.py` - 1 pair (26 lines) - CANDIDATE

- **Evidence**: DuckDB and DuckLake forward the same tuning, verbosity and
  driver keys. GizmoSQL shares the driver and verbosity keys, but not the
  same tuning list. Keep its tuning handling separate.
  `base/config_utils.py` already owns `TUNING_FORWARD_KEYS`,
  `PLAN_FORWARD_KEYS`, and `FETCH_FORWARD_KEYS`.
- **Candidate**: add `DRIVER_FORWARD_KEYS` (and the verbosity pair) next to
  the existing constants and use them in the three adapters; `gizmosql.py`
  already names its copy `_DRIVER_FORWARD_KEYS`. Key order and the
  `if key in config` (not `is not None`) semantics must not change. The
  surrounding `from_config` logic differs per adapter and stays.

### C-13: Credential and adapter key lists - 2 pairs (16-18 lines) - ACCEPTED, one narrow candidate

- `platforms/credentials/redshift.py` 269-285 ↔ `platforms/redshift.py`
  304-320: the credential-to-adapter key tuple and the `_build_config`
  field list share a 16-line run, but the lists are not the same set:
  the credential tuple includes `database`, while the config list omits it
  (generated database name) and adds `aws_session_token`,
  `disable_result_cache`, and `strict_validation`. Accepted: unifying would
  forward different keys to the adapter.
- `databricks/__init__.py` 31-49 ↔ `databricks/adapter.py` 579-597: the
  config field list in the platform hook and the `from_config` forwarding
  list share a common run of Unity Catalog, region, Delta, and Hudi keys. **Candidate**: one
  module-level tuple for those keys, used by both; the adapter's extra
  `gateway` key and the tuning keys stay local to `from_config`.

AST-only top groups (not pylint pairs): `build_*_duckdb` equivalence builders
(4 copies, 63 lines), `_register_all_queries` (5 copies, 56 lines), the
`q8`/`q2` variant implementations, and the paired `_measure_*` and
`_analyze_*` functions.

### Extraction candidates from this review

The existing extraction tickets are ranked by benefit relative to risk:

1. [C-03: query-plan parser helpers](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c03-query-plan-parser-helpers-20261205.json).
2. [C-12: common driver and verbosity keys](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c12-duckdb-ducklake-forward-keys-20261205.json).
3. [C-08: TPC-DS table lists](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c08-tpcds-table-lists-constants-20261205.json); [C-05: TPC-H columns](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c05-tpch-columns-from-schema-20261205.json).
4. [C-10: JoinOrder query grouping](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c10-joinorder-query-grouping-20261205.json); [C-11: Glue schema creation](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c11-glue-create-schema-helper-20261205.json).
5. [C-04: per-query timing](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c04-benchmark-timing-loop-20261205.json); [C-06: YAML schema loader](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c06-yaml-schema-loader-20261205.json).
6. [C-02 and C-13: variant registry and Databricks keys](https://github.com/BenchBox-dev/BenchBox/blob/todo-state/items/dup-c02-c13-small-extractions-20261205.json).

Pairs in C-01, C-07, C-09, the `nyctaxi`/`tsbs_devops` schema pair, the
`__all__` lists, the `read_primitives` projection tuples, and the Redshift key
lists stay as accepted residuals.

## Next Review

Re-run the inventory with the commands above, replace the measured-tree
line with the resulting `develop` SHA, and update the snapshot table. Then:

- Reassess candidates against their existing tickets. File a new item only
  for an untracked extraction with a distinct benefit.
- Do not change `[tool.benchbox.duplicates].threshold` or `ignore_rules` in
  `pyproject.toml` from this record alone; a rebaseline needs an owner
  decision per `docs/internal/quality-gate-policy.md`.

R-02, R-04, R-06, R-07, R-08, and the R-09 behavior pairs are resolved (see
above). The remaining pylint pairs are dominated by the TPC-H/TPC-H Avoc query
variants and intentional forks (R-05).
