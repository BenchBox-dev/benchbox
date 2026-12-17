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
   - the visibility evidence.

   The evidence is keyed by the executed-audit receipt digest, the ETL SQL
   digest, the engine version and the SQLGlot fork wheel. It is rerun only
   when one of those changes.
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

An engine whose own audit cannot finish within two hours, after approved
rewrites and standard tuning, is not supported. There is no DuckDB-export audit
fallback for SQL engines.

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

Engines are delivered in ordinary pull requests of one or two engines. When an
engine gets stuck, try existing approved mechanisms first: registered rewrites,
the shadow-swap load strategy and standard tuning. Then allow up to three
documented fix attempts. After that the engine is set aside with its evidence,
and work continues on the others. Only cloud spend, a larger host, a new
TPC-DI-only setting or a semantics-changing audit modification needs the
owner.

## Reference warehouses

Engines are compared with DuckDB warehouses that are generated once and kept
under `~/Developer/benchmark_runs/tpcdi-reference/` (`sf0.01`, `sf3`, `sf5`).
Each directory records the BenchBox commit, the ETL SQL digest and a SHA-256
manifest of its export. These directories are exempt from per-session cleanup.
They are regenerated only when the shared ETL SQL digest changes.

## Order and estimate

Removing the legacy DIGen generator comes before new engine work. TPC-DI
generation with a data organization option fails with an explicit error
naming plain generation until native organized generation exists.

| Order | Engines | Basis |
|---|---|---|
| 1 | PostgreSQL, CedarDB | PostgreSQL's SF3 warehouse already equals DuckDB's; CedarDB shares the dialect |
| 2 | Doris, StarRocks | Shared lineage; row updates need a unique-key or primary-key table model |
| 3 | Trino, Presto | Need a writable connector; highest uncertainty |
| 4 | LakeSail | Spark dialect through pysail |
| 5 | Polars, then pandas | New DataFrame ETL; a half-day feasibility check of SF3 memory and Delta Lake consistent reads comes first |

A fork-gap survey of every remaining dialect comes first, so the needed
SQLGlot rewrites ship in one fork release instead of one per engine.

Measured engineering time for the first engines:

| Engine | Time | Span |
|---|---|---|
| ClickHouse Local | about 11 hours | dispatch to verified change |
| PostgreSQL | under one day | dispatch to a warehouse equal to DuckDB's |
| DataFusion | about 31 hours | including the shared engine interface it introduced |

The shared pull-request stage took about 39 hours for two engines, not counting
a 57-hour wait on a fork review. On that basis the seven SQL engines take
roughly three to four weeks, and the DataFrame modes two to four more.
