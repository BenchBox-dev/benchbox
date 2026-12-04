---
title: Duplication Residuals
status: living-document
owner: Joe Harris
last_reviewed: 2026-12-04
---

# Duplication Residuals

This document catalogues duplicate-code clusters surfaced by
`pylint --disable=all --enable=duplicate-code --min-similarity-lines=15 benchbox/`
that have been **intentionally left unconsolidated**, along with the rationale.
New clusters should be added here only after confirming that extraction would
collapse meaningful platform differences or require cross-boundary refactors
owned by separate work.

## Snapshot (2026-12-04)

The two metrics below measure different things and are not interchangeable.
AST counts duplicated function-body lines; pylint counts duplicated
line-span pairs between two files.

- **Measured tree**: origin/develop `07bced93625bed2fe87bf0a636528008aca0a12f`
  + PR #4641 head `66fcf9ae5d95942304f4273ef6f6f9992d489792`
  + PR #4665 head `f5cb5de32598934f991915445b9f8cc7250ff6e4`, merged into a
  detached worktree. Re-measure on `develop` after both PRs land and update
  this section.
- **Toolchain**: CPython 3.12.15, pylint 4.1.5 (parser library 4.4.0), run through
  `uvx` so no dependency is added.

| Metric | Command | Scope | Unit | Result |
|---|---|---|---|---|
| AST clone detection | `make duplicate-check-verbose` (`scripts/check_duplicate_code.py`, `min_lines = 10`) | `benchbox/` functions of 10+ lines | duplicated function-body lines | 1,767 lines, 91 groups, 105 instances (ceiling 8,073) |
| pylint R0801 | `uvx --from pylint==4.1.5 pylint --disable=all --enable=duplicate-code --min-similarity-lines=15 benchbox/` | all of `benchbox/` | cluster pairs of 15+ similar lines | 55 pairs, largest 99 lines |

Earlier snapshots, for orientation only (different tree states, same units):

| Snapshot | AST duplicated lines (groups) | pylint cluster pairs | Largest pylint pair |
|---|---|---|---|
| w1 baseline | not recorded | ~110 | 632 lines (lakesail_df ↔ pyspark_df) |
| w6 (post-w5) | not recorded | 102 | 334 lines (lakesail_df ↔ pyspark_df) |
| origin/develop `e923bd7973` | 1,818 (94) | not recorded | not recorded |
| **2026-12-04 (tree above)** | **1,767 (91)** | **55** | **99 lines (`core/dataframe/context.py` ↔ `expression_family.py`)** |

The 2026-12-04 pylint count of 55 pairs is above the original ≤50 stretch goal
and no longer led by the LakeSail/PySpark pair, which pylint no longer reports
(see R-03). pylint attributes every R0801 message to
`benchbox/validation/__init__.py:1`; the pair files are listed in the message
body.

### Reproducing the inventory

There is no committed inventory file. Regenerate it with:

```bash
make duplicate-check-verbose
uv run -- python scripts/check_duplicate_code.py --json --top-n 1000
uvx --from pylint==4.1.5 pylint --disable=all --enable=duplicate-code \
  --min-similarity-lines=15 benchbox/
```

The pylint run takes several minutes on the full package. Record the tool
version, the command, the commit SHA, and the unit next to every number so the
two metrics stay separate.

### Remaining clusters by disposition

1. **Open follow-ups with a concrete extraction target**: R-02 (12 pairs),
   R-07 (1 pair), R-09 (3 pairs between the family adapters).
2. **Accepted residuals**: R-01, R-03, R-05, R-10, the R-08 lock and
   `OperationResult` leftovers, and the R-09 abstract-signature mirror.
3. **Resolved since the last review**: R-04, and the partial extractions in
   R-07 and R-09.
4. **Not yet classified**: see "Clusters Not Yet Classified".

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

### R-02: Query row-count validation and logging wrapper - OPEN, extraction target

- **Pattern**: the `QueryValidator().validate_query_result(...)` call followed
  by the `warning_message` / `FAILED` / `PASSED` verbose-log ladder, then
  `_build_query_result_with_validation(...)`. 16 adapter files construct
  `QueryValidator()` inline under `benchbox/platforms/`; `core/benchmark_mixins.py`
  carries a variant of the same block.
- **Evidence (pylint, 2026-12-04 tree)**: 12 pairs of 22-34 lines:
  `databricks/adapter.py` ↔ `presto_trino_adapter_base.py` (34),
  `databend/adapter.py` ↔ `firebolt.py` (30), `core/benchmark_mixins.py` ↔
  `firebolt.py` (30) and `databend/adapter.py` (29), `base/spark_execution_mixin.py` ↔
  `firebolt.py` (27), `databend/adapter.py` (26) and `presto_trino_adapter_base.py` (23),
  `firebolt.py` ↔ `presto_trino_adapter_base.py` (26), `databend/adapter.py` ↔
  `databricks/adapter.py` (26), `sqlite.py` (24) and `duckdb.py` (22), and
  `firebolt.py` ↔ `sqlite.py` (22). `redshift.py` no longer pairs with the
  others because its block now sits between timing and query-stats code, but it
  still repeats the same 20-line validate-and-log ladder.
- **Why it is not resolved**: `benchbox/platforms/base/` was split into cohesive
  modules, and `base/sql_execution.py` now owns one validate-and-build path, but
  no `_validate_row_count_and_log()` helper exists on the base adapter. The
  adapters that keep their own execution loop (timing ledger, gateway, request
  accounting) still inline the ladder.
- **Follow-up**: add one helper next to `_build_query_result_with_validation`
  that takes `(benchmark_type, query_id, actual_row_count, scale_factor,
  stream_id)` and returns the `ValidationResult` after logging, then migrate
  the 16 call sites. The ladder is identical across sites; the timer
  placement (`outside_query_timer`) must stay with the caller.
- **Status**: Open; concrete extraction candidate, not blocked.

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
- **Evidence (2026-12-04)**: pylint reports no pair between `lakesail_df.py`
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
- **Evidence (2026-12-04)**: pylint reports no pair between `presto.py` and
  `trino.py`. The only pairs involving `presto_trino_adapter_base.py` are the
  R-02 validation ladder.
- **Status**: Resolved. The per-platform methods that remain differ by SQL
  syntax and driver behavior and stay separate.

### R-05: TPC-H ↔ TPC-H skew (52 lines)

- **Pattern**: the public wrapper in `benchbox/tpch.py` and
  `benchbox/tpch_skew.py` share the `get_query` argument validation and
  delegation scaffolding. The earlier 108-line figure covered more of the
  generator scaffolding; pylint on 2026-12-04 reports a single 52-line pair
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
  Re-checked 2026-12-04: still no pair between `tpch/throughput_test.py` and
  `tpcds/throughput_test.py`; the only TPC-H ↔ TPC-DS pairs are in
  `official_benchmark.py` (see "Clusters Not Yet Classified").
- **Status**: Resolved 2026-04-14.

### R-07: AI primitives ↔ metadata primitives query managers (32 lines) - PARTIALLY RESOLVED

- **Pattern**: `AIQueryManager` and `MetadataPrimitivesQueryManager` repeat
  catalog loading, `_build_category_index`, `catalog_version`,
  `get_query_entry`, `get_all_queries`, `get_queries_by_category`,
  `get_query_categories`, and the head of `get_supported_queries`.
- **Resolved part**: `BaseQueryCatalogMixin` in
  `benchbox/core/query_catalog_base.py` now owns `get_query` and
  `has_variant` (also used by `read_primitives`), typed through a
  `CatalogEntry` protocol.
- **Evidence (pylint, 2026-12-04)**: one remaining pair,
  `ai_primitives/queries.py` 14-46 ↔ `metadata_primitives/queries.py` 14-46
  (32 lines).
- **Follow-up**: move the category index and the four getters into
  `BaseQueryCatalogMixin`, parameterized by the entry type. The typing prerequisite
  is already in place; the work is mechanical and local to three modules.
  `get_query_cost_estimate` and the catalog loader stay in the AI manager.
- **Status**: Open; concrete extraction candidate, not blocked.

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
- **Current residuals (2026-12-04)**: one pylint pair of 23 lines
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

### R-09: expression_family ↔ pandas_family DataFrame adapters - PARTIALLY RESOLVED

- **Pattern**: the two family bases formerly each carried `_run_query_phase`,
  `_load_table_data`, and `_persist_results` orchestration shells.
- **Resolved part**: neither module defines those methods now. Both adapters
  inherit `BenchmarkExecutionMixin` from
  `benchbox/platforms/dataframe/benchmark_mixin.py`, and the per-call result
  dicts come from `_result_helpers.py`.
- **Evidence (pylint, 2026-12-04)**: three pairs remain between
  `expression_family.py` and `pandas_family.py`: 43 lines (end of
  `execute_query` through the start of `execute_query_profiled`), 35 lines
  (`get_context` and the `load_table` format-detection prologue), and 22 lines
  (the profiled-query row-count and memory-metric block). A fourth pair of 99
  lines, `core/dataframe/context.py` 198-297 ↔ `expression_family.py` 501-606,
  is the abstract method signature list (`date_sub`, `cast_date`, `read_csv`,
  `window_*`, and so on) that `ExpressionFamilyAdapter` redeclares with
  `Expr`/`LazyDF` types.
- **Rationale for the 99-line pair**: it duplicates signatures, not behavior.
  The redeclaration gives each family its own `Expr`/`LazyDF` typing, and the
  `DataFrameContext` protocol keeps the cross-family contract. Accepted.
- **Follow-up for the three 22-43 line pairs**: hoist the shared
  query-result and profiling-metric blocks into `BenchmarkExecutionMixin`
  hooks, leaving the engine-specific `collect`/`scan` calls in each family.
  The Protocol migration that previously gated this work is complete.
- **Status**: Open for the three behavior pairs (concrete candidate);
  Accepted for the signature mirror.

### R-10: `get_normalized_result_metadata` across warehouse adapters - ACCEPTED

- **Pattern**: eight concrete adapters define `get_normalized_result_metadata`:
  `athena.py`, `bigquery.py`, `clickhouse_cloud.py`, `databricks/adapter.py`,
  `ducklake.py`, `firebolt.py`, `redshift.py`, `snowflake.py`. The base default
  is `ResultCaptureMixin.get_normalized_result_metadata`, which calls
  `build_default_normalized_result_metadata`.
- **Evidence (2026-12-04)**: neither the AST check nor pylint reports a group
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

## Clusters Not Yet Classified

The 2026-12-04 pylint run reports these pairs outside R-01 to R-10. They have
not been evaluated for extraction. Parser, lock, and dry-run similarities
should not be unified without a separate behavior review.

| Area | Pairs | Sizes (lines) |
|---|---|---|
| `core/tpch/dataframe_queries.py` ↔ `core/tpchavoc/dataframe_queries/q05,q07,q08,q12` | 12 | 19-41 |
| `core/tpchavoc` variant modules (`queries`, `variant_sets`, `variants`) | 2 | 24-32 |
| `core/query_plans/parsers` (datafusion↔redshift, clickhouse↔spark, databend↔questdb, fabric_warehouse↔firebolt) | 4 | 22-37 |
| `core/simple_benchmark_mixin.py` ↔ `h2odb/benchmark.py`, `read_primitives/benchmark.py` | 2 | 37-49 |
| `core/dataframe/data_loader.py`, `datavault/etl/transformer.py`, `read_primitives/dataframe_queries.py` | 3 | 16-34 |
| Schema declarations (`nyctaxi` ↔ `tsbs_devops`, `amplab` ↔ `h2odb`) | 2 | 31-52 |
| `tpcds/official_benchmark.py` ↔ `tpch/official_benchmark.py` | 2 | 20-32 |
| `tpcds/generator/filesystem.py`, `tpcds/constants.py`, `validation/engines.py` | 3 | 18-26 |
| `nyctaxi/benchmark.py` ↔ `tsbs_devops/benchmark.py` | 1 | 30 |
| `joinorder` ↔ `joinorder_synthetic` queries | 1 | 24 |
| `platforms/aws/emr_serverless_adapter.py` ↔ `glue_adapter.py` (`create_schema`, also AST) | 1 | 29 |
| `platforms/duckdb.py` ↔ `ducklake.py` | 1 | 26 |
| `platforms/credentials/redshift.py` ↔ `redshift.py`, `databricks/__init__.py` ↔ `adapter.py` | 2 | 16-18 |

AST-only top groups (not pylint pairs): `build_*_duckdb` equivalence builders
(4 copies, 63 lines), `_register_all_queries` (5 copies, 56 lines), the
`q8`/`q2` variant implementations, and the paired `_measure_*` and
`_analyze_*` functions.

## Next Review

Re-run the inventory with the commands above after PRs #4641 and #4665 merge,
replace the measured-tree line with the resulting `develop` SHA, and update
the snapshot table. Then:

- Land the R-02 base-adapter helper, the R-07 mixin extension, and the R-09
  `BenchmarkExecutionMixin` hooks, or record why each was declined.
- Classify the pairs under "Clusters Not Yet Classified".
- Do not change `[tool.benchbox.duplicates].threshold` or `ignore_rules` in
  `pyproject.toml` from this record alone; a rebaseline needs an owner
  decision per `docs/internal/quality-gate-policy.md`.

R-04, R-06, and R-08 are resolved (see above). The remaining pylint pairs are
dominated by the R-02 validation ladder, the TPC-H/TPC-H Avoc query variants,
and intentional forks (R-05).
