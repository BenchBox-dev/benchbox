# TPC-DI platform qualification

This page defines when BenchBox supports an engine for TPC-DI, how a new engine
is qualified, and how a supported engine stays verified.

## Definition of supported

A SQL engine is supported for TPC-DI when all of these hold:

1. **Cross-engine equality at SF0.01.** A full TPC-DI run at SF0.01 on the
   engine exports a warehouse that equals DuckDB's export of the same input,
   row for row and value for value (`scripts/tpcdi/compare_warehouses.py`).
   Pip-installable engines run this check in CI. Container engines provide a
   local receipt whenever their rendered TPC-DI SQL or engine image changes,
   and CI requires that receipt.
2. **SF3 evidence.** One SF3 run on the reviewed code records:
   - the engine's own audit passing all 258 rows within two hours;
   - lossless equality with DuckDB's SF3 export over all 20 warehouse tables;
   - the visibility executions, beside the checks under
     [Data visibility](#data-visibility).

   The evidence is keyed by the executed-audit receipt digest, the ETL SQL
   digest, the engine version and the SQLGlot fork wheel. It is rerun only
   when one of those changes. The hosted `TPC-DI SF3 evidence` workflow
   produces it for every admitted engine; a new ETL SQL digest is accepted only
   from a green run of that workflow.
3. **Audit-modification proof.** Each declared audit modification:
   - changes the rendered audit SQL;
   - gives the same outcome as the original audit on every warehouse of the
     SF0.01 broken-warehouse matrix;
   - gives the same outcome at SF3 and SF5 on DuckDB.

   Agreement is approved in advance. Disagreement stops the engine.
4. **Review and publication.** The change merges with required CI and hosted
   review, and the engine's results are published through the normal
   publication path.

DataFrame modes run the unmodified audit in DuckDB over the exported Delta Lake
warehouse (audit engine `duckdb-export`) and meet the same export-equality
rule.

### Polars (DataFrame mode)

Polars runs the ETL through the shared expression layer over the native
generator's files, following the canonical ETL SQL statement by statement. The
transforms live in `benchbox/core/tpcdi/dataframe/family/` and import no engine
library (a test fails otherwise), so the same code runs on every engine of the
expression family; `benchbox/core/tpcdi/dataframe/SQL_MAPPING.yaml` names the
function that mirrors each SQL file and a test fails when a SQL file changes
without its mapping being updated. At each commit point (historical load,
incremental 1 and 2) the warehouse data, messages and audit inputs are written
to Delta Lake inside the timed phase. Visibility queries and the unmodified audit run in DuckDB over
the Delta tables (audit engine `duckdb-export`, untimed). The profile
(`polars_tpcdi_rewrites.py`) qualifies polars, deltalake and duckdb versions
together, and the SF0.01 CI step compares its export with DuckDB's. Publication
of Polars results is a separate step.

An engine whose own audit cannot finish within two hours, after approved
rewrites and standard tuning, is not supported. There is no DuckDB-export audit
fallback for SQL engines.

## Data visibility

While an incremental update runs, a reader can see part of a batch: some steps
applied and others not yet. TPC-DI clause 4.3.5.2 allows this. BenchBox does not
publish a batch as a whole.

`reader` below is
`tests/integration/core/test_tpcdi_concurrent_reader_visibility.py`, which runs
on DuckDB, DataFusion, ClickHouse Local and Polars.

| Guarantee | Clause | Test that fails when it is broken |
| --- | --- | --- |
| A reader sees each step only before or after it | 4.3.5.2 | `reader`: `*_reader_sees_each_step_only_before_or_after_*` |
| Every account, trade, balance, holding and watch row has its customer and account | 4.3.3, 4.3.5.2 | `reader`: `*_follows_the_specification` |
| No table disappears and no committed row is lost, also after a mid-batch failure | 3.4.7.2, 4.3.5.8 | `reader`: `*_follows_the_specification`, `*_mid_batch_failure_*` |
| The visibility queries run in their own session | 7.3.7 | `tests/unit/platforms/test_datafusion_tpcdi.py`: `test_another_session_reads_and_writes_while_a_publication_is_in_progress` |
| Fact rows and fact rows joined to dimensions agree within one visibility query, for BenchBox's sessions | 7.3 | `test_a_visibility_statement_holds_back_the_next_publication` in `tests/unit/platforms/test_datafusion_tpcdi.py` and `test_clickhouse_local_tpcdi.py` |

On DataFusion and ClickHouse Local the last guarantee comes from a BenchBox lock
that makes visibility statements and publications exclude each other. It is not
a property of either engine, which do not give a statement with several tables
one snapshot. A session without the lock can see newer fact rows than dimension
rows.

ClickHouse commits an `INSERT ... SELECT` larger than about 1,048,449 rows in
several parts, and a reader can see some parts before others. Steps published
with `EXCHANGE TABLES` are not affected; the direct fact inserts are. Those stay
below that size at supported scales: a whole incremental batch has at most
19,900 source rows at SF3 and 33,455 at SF5.

## Accepted digests

The corpus rule checks three values in every TPC-DI bundle against append-only
lists of accepted values per platform in
`benchbox/core/results/corpus_rule_data.json`:

- the executed-audit receipt (`executed_sql_sha256_by_platform`);
- the ETL SQL digest (`tpcdi_etl.accepted_sql_sha256`);
- the approved-modification sequence (`accepted_modification_sequences`).

`scripts/generate_corpus_rule_data.py --write` appends the current render and
never removes an entry. A bundle produced by an earlier BenchBox version
therefore stays valid after a SQLGlot update or an ETL change. Withdrawing an
accepted value is a deliberate hand edit with its reason in the pull request.
For example, DuckDB keeps the ETL digest from before the trade-alert precision
fix, but DataFusion and ClickHouse Local do not, because the earlier SQL lost
trailing zeros on ClickHouse.

## Qualifying a new engine

1. Write the engine's profile (four strategies, named fork rewrites,
   registered audit modifications) and hooks (ingest, clone and swap, export,
   independent visibility session). Use only settings from
   `harness_settings()`, each proven necessary by a failing probe. Translator
   gaps are named fork rewrites, never per-platform SQL text.
2. Iterate at SF0.01 against the DuckDB export.
3. Open the pull request and get hosted review. For each blocking finding,
   state the impact removed and why the fix is the smallest that removes it.
   Look for a harness- or profile-level fix before one that needs a fork
   release.
4. Run SF3 once on the reviewed code through `make heavy-run`.
5. Run the audit-modification proof.
6. Merge, then publish the engine's results and enable its seed cells.

Engines are delivered in ordinary pull requests of one engine each. When an
engine gets stuck, try existing approved mechanisms first: registered rewrites,
the shadow-swap load strategy and standard tuning. Then allow up to three
documented fix attempts. After that the engine is set aside with its evidence,
and work continues on the others. Only cloud spend, a larger host, a new
TPC-DI-only setting or a semantics-changing audit modification needs the
owner.

## Container engine cross-check receipts

PostgreSQL, CedarDB, Doris, StarRocks, Trino and Presto are container engines.
Some run in CI containers (PostgreSQL and Trino in `docker-integration.yml`,
CedarDB and Trino in `seed-corpus.yml`), but a local container is started only
through `mocker`, never `docker`. The receipt below is produced locally. For
each of them that is admitted for TPC-DI, a committed receipt at `quality/tpcdi-crosscheck/<platform>.json`
records a passing SF0.01 cross-check against the retained DuckDB SF0.01
reference.

Produce or refresh a receipt through the host lock:

```bash
make heavy-run HEAVY_ADMIT_WAIT=60 CMD='make tpcdi-crosscheck PLATFORM=postgresql'
```

The target refuses to run outside the heavy-work lock. Inside it, the target:

1. starts the engine's container from `docker/<platform>/docker-compose.yml`
   with `mocker`;
2. runs `benchbox run --platform <platform> --benchmark tpcdi --scale 0.01
   --phases generate,load,power` with `BENCHBOX_TPCDI_WAREHOUSE_EXPORT` set;
3. compares the export with the retained SF0.01 reference using
   `scripts/tpcdi/compare_cross_engine.py`;
4. writes the receipt, whether the comparison passed or not, and stops the
   container.

The target exports `BENCHBOX_DATA_DIR` as a fresh scratch directory before it
starts the container, so engines that bind-mount it (Trino, Presto) read the
generated data, and it removes the directory afterwards.

`CROSSCHECK_ARGS` accepts only `--platform-option KEY=VALUE` pairs; the target
refuses any other `benchbox run` argument, and keys that name a host, port,
endpoint or other connection, so a receipt always describes the compose-pinned
container at SF0.01. The accepted arguments are recorded in the receipt's
`command`. The target also refuses an engine with no golden-corpus entries and an
environment variable that overrides the compose file's image.

A receipt holds:

- `platform` and `scale_factor` (`0.01`);
- `render_digest`: SHA-256 over every golden-corpus entry of that platform in
  `tests/unit/sql_compat/golden_corpus/{frozen,recorded}/area_tpcdi_*.json`;
- `image`: the image reference declared in the engine's compose file, with its
  digest pin;
- `result`: `passed` or `failed`;
- `benchbox_commit`, `reference_manifest_sha256`, `run_date_utc` and `command`,
  all required by the CI check.

`scripts/check_tpcdi_crosscheck_receipts.py` runs in the lint CI job. For each
admitted container engine that was not admitted at the PR base, or whose render
digest or image reference differs from the base, it requires a receipt whose `render_digest` and `image` equal
the new values and whose `result` is `passed`. A missing, stale or failing
receipt fails the job and prints the command above. The check starts no
container, and it passes when no container engine is admitted.

## Reference warehouses

Retained DuckDB TPC-DI warehouse exports are the reference that other engines'
exports are compared against. They are exempt from per-session cleanup and
live outside the repository, one directory
per scale, each with an `export/` directory and a `provenance.json` beside it:

```text
~/Developer/benchmark_runs/tpcdi-reference/sf0.01/{export/,provenance.json}
~/Developer/benchmark_runs/tpcdi-reference/sf3/{export/,provenance.json}
~/Developer/benchmark_runs/tpcdi-reference/sf5/{export/,provenance.json}
```

`export/` is what `BENCHBOX_TPCDI_WAREHOUSE_EXPORT` writes: one Parquet file per
warehouse table (20 tables) and `manifest.json` with each table's `rows` and
`sha256`. A reference is kept only when DuckDB's run is PASSED with 258/258
audit rows.

### Provenance fields

`provenance.json` records:

- `benchbox_commit`: the clean develop commit that ran the pipeline;
- `benchbox_datagen_version`: the `benchbox-datagen` version that generated the source;
- `etl_sql_sha256`: digest of the ETL SQL the run executed;
- `executed_audit_sql_sha256` (the executed-audit receipt digest) and
  `original_audit_sql_sha256`;
- `audit` (`258/258`, status `OK`) and `result_status` (`PASSED`);
- `duckdb_version`;
- `manifest_sha256`: SHA-256 of `export/manifest.json`;
- `run_date_utc` and `host` (`uname -a`);
- `command`: the exact command;
- `source_data_sha256` (SF0.01, downsampled) or `source_report_sha256` (SF3 and above).

### Regeneration

Run on a clean checkout of develop, through the host lock, with a new dated
output directory:

```bash
OUT=$HOME/Developer/benchmark_runs/tpcdi-reference-scratch/sf3
RUN="BENCHBOX_OUTPUT_DIR=$OUT BENCHBOX_TPCDI_WAREHOUSE_EXPORT=$OUT/export uv run -- benchbox run --platform duckdb --benchmark tpcdi --scale 3 --phases generate,load,power --platform-option allow_third_party_extensions=true"
make heavy-run HEAVY_ADMIT_WAIT=60 CMD="$RUN"
```

Use `--scale 0.01`, `3` or `5` for the other references. Check that the result is
PASSED with 258/258 audit rows, then move `export/` to
`~/Developer/benchmark_runs/tpcdi-reference-<YYYYMMDD>/sf<scale>/`, write
`provenance.json` beside it, and delete the scratch output (`datagen/`,
`databases/`, `results/`).

Each retained reference was built with `benchbox-datagen` 0.4.4. Version 0.4.5
produces identical staging data: the SF0.01 `source_data_sha256`, the SF3 and SF5
`source_report_sha256` and every per-file digest in the contract registry matched
(checked on 2026-12-20).

Regenerate when the shared ETL SQL digest or the source data digest changes.
Regeneration always
goes to a new dated directory and never overwrites an existing reference. Retire an old reference only after the platform comparisons
that used it are recorded.

Two SF0.01 runs of the same commit differ byte-for-byte in seven tables
(`DImessages`, `DimAccount`, `DimCompany`, `DimCustomer`, `FactCashBalances`,
`FactMarketHistory`, `FactWatches`) with equal row counts, and
they are equal under the order-insensitive multiset comparison in
`scripts/tpcdi/compare_warehouses.py` (`multiset_difference`). Compare
references by that check, not by file hash.

### Checks

Every table's SHA-256 must match its file:

```bash
uv run -- python - <<'EOF'
import json, hashlib, pathlib
d = pathlib.Path("~/Developer/benchmark_runs/tpcdi-reference/sf3/export").expanduser()
for n, e in json.loads((d / "manifest.json").read_text())["tables"].items():
    assert hashlib.sha256((d / f"{n}.parquet").read_bytes()).hexdigest() == e["sha256"], n
EOF
```

An export compared with itself is identical (exit 0), and a changed value is
reported (exit 1):

```bash
uv run -- python scripts/tpcdi/compare_cross_engine.py REFERENCE/export REFERENCE/export
```

Compare another engine's export with the reference:

```bash
uv run -- python scripts/tpcdi/compare_cross_engine.py REFERENCE/export OTHER/export
```

`compare_warehouses.py` also verifies the manifest checksums when it loads an
export.

### Audit modification proof

A platform's audit modifications are proven against a scratch copy of a
reference export. `--audit-modifications` fails, naming the modification, when
one leaves the rendered audit unchanged when applied alone. `--broken-matrix`
builds ten broken warehouses (empty, Batch 1 only, and each `Dim*` table
truncated), runs the original and modified audit on each in one invocation,
and fails on any disagreement. It also lists the modified audit pieces that no
broken warehouse made fail:

```bash
uv run -- python scripts/tpcdi/compare_warehouses.py REFERENCE/export --audit-only --broken-matrix --audit-platform datafusion
```

## Scope and delivery order

[The scope table](../../quality/tpcdi-scope-table.md) is the scope: it lists every platform in
the manifest with its TPC-DI disposition (supported, planned, family, blocked,
out, or not evaluated). It is generated from the manifest, the admitted
profiles and `benchbox/core/tpcdi/scope_dispositions.json`. Regenerate it with
`uv run -- python scripts/check_tpcdi_scope_table.py --write`; `make tpcdi-scope-table-check` fails on drift. A new
manifest platform appears as `not evaluated` until someone records a
disposition for it.

Removing the legacy DIGen generator comes before new engine work. TPC-DI
generation with a data organization option fails with an explicit error
naming plain generation until native organized generation exists.

Delivery has three steps:

1. Write the unadmitted profiles for the planned engines.
2. Run one discovery run over them to find the dialect gaps together, so the
   needed SQLGlot rewrites ship in one fork release instead of one per engine.
3. Admit engines in any order, one engine per pull request.

Measured engineering time for the first engines:

| Engine | Time | Span |
|---|---|---|
| ClickHouse Local | about 11 hours | dispatch to verified change |
| PostgreSQL | under one day | dispatch to a warehouse equal to DuckDB's |
| DataFusion | about 31 hours | including the shared engine interface it introduced |

The shared pull-request stage took about 39 hours for two engines, not counting
a 57-hour wait on a fork review. On that basis the seven SQL engines take
roughly three to four weeks, and the DataFrame modes two to four more.
