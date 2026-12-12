# DataFrame plan capture contract

`--capture-plans` on a DataFrame platform records one plan per measurement row. What a row carries depends on the engine.

| Engine | Capability | Source | Row fields | Plans companion `plan_format` |
| --- | --- | --- | --- | --- |
| DataFusion | `dag` | `df.logical_plan()` text, parsed by the DataFusion parser | `query_plan` (`QueryPlanDAG`), `plan_fingerprint`, `plan_capture_time_ms` | `dag` |
| PySpark | `dag` | `df.explain(extended=True)` text, parsed by the Spark parser (`pyspark` resolves to it) | same as DataFusion | `dag` |
| LakeSail | `dag` | PySpark capture over Spark Connect, Spark parser | same as DataFusion | `dag` |
| Databricks (DataFrame mode) | `dag` | PySpark capture on the Databricks Connect result frame, Spark parser | same as DataFusion | `dag` |
| Polars | `raw_text` | `LazyFrame.explain()` optimized and unoptimized text | `query_plan` (raw `QueryPlan`), `plan_fingerprint` (text hash), `plan_capture_time_ms` | `text` |
| Pandas, Dask, cuDF | `unsupported` | none: eager engines build no plan | `plan_capture_error`; counted in `capture_failures` with reason text | none |

`plan_fingerprint_normalized` is added to DAG rows when `--normalize-plan-literals` is set.

Polars has no parser, so its plan stays raw text: no DAG and no plan comparison. `benchbox show-plan` prints the stored text and `compare --include-plans` skips it. Strict plan capture raises `PlanCaptureError` with reason `unsupported` on Pandas, Dask and cuDF.

Expression-family engines (Polars, DataFusion, PySpark, LakeSail) capture after the query is collected, so planning work that the engine caches on the frame (Spark analysis and optimization) is paid by the measured collect and not moved into `plan_capture_time_ms`. Capture time is reported in `plan_capture_time_ms` and subtracted from the measured execution time. Strict capture therefore raises after one execution of the query. SDK imports stay lazy: LakeSail and Databricks reuse the PySpark helper and import nothing from their client packages during capture.

SQL and DataFrame power results use the same plan keys. `Q1#0:power` identifies Q1 on power stream 0; `Q1#0:power:2` identifies its second official run. When plan bodies differ within a run, each distinct body has an iteration suffix: `Q1#0:power:2:i3` carries numeric `iteration: 3`. Identical bodies are stored once, with the last iteration that produced them. The loader attaches the plan and capture time to that execution only. Older query-only and stream-only keys can still identify an execution when the primary result disambiguates them.

Plan text is redacted at capture time, before any plan is parsed or fingerprinted. The loaded data directories and the working directory are replaced by `<redacted>` and the rest of the path is kept, so `/srv/d/tpch_sf1/lineitem.parquet` becomes `<redacted>/lineitem.parquet` and the parsers still derive table names from it. Paths under the home directory that are not under a loaded data directory, and paths that match the private-path detector, are replaced whole by `<redacted>`. An absolute path outside those roots that the detector does not match is not redacted, so check a companion with `find_public_path_leaks` and review any other absolute path before publishing it. Fingerprints of plans under a loaded data directory do not depend on the machine's paths.

Accepted limit: the private-path detector matches only its known roots (`~`, `/Users`, `/home`, `/root`, `/private`, `/var/folders`, `/var/run`, `/Volumes`, `/tmp`, `/mnt`, `/opt`), Windows drive letters, UNC paths, the current home directory (`$HOME`, read the same way redaction reads it; `/`, empty and neutral placeholder homes are ignored) and any configured roots. An absolute path elsewhere, such as `/srv/...`, is flagged and redacted only when its directory is configured as a root. The known root list and the detector are deliberately not widened to every absolute path. The configured-roots mechanism is the `roots` argument of `find_public_path_leaks`, `anonymize_plans_payload` and `redact_plan_local_paths`: capture passes the loaded data directories, and `benchbox publish` passes the source bundle's directory. Add the directory that holds your data or outputs there when it lies outside the known roots. `anonymize_plans_payload` redacts top-level `errors` text the same way as plan text.

## Text fingerprints

A captured plan that cannot be structured into a `QueryPlanDAG` (Polars, or any DataFrame engine without a parser) but has non-empty plan text gets `plan_fingerprint` set to the SHA-256 hex digest of the UTF-8 plan text. The text is hashed after local-path redaction, so the digest does not depend on a machine path. The companion entry records `fingerprint_kind: "text"` whenever an entry has a fingerprint and its plan is stored as text; structural fingerprints carry `fingerprint_version` and no `fingerprint_kind`. A text entry has no `fingerprint_version`, so a reader must not compare it with a structural fingerprint.

Limits:

- Before hashing, Polars capture replaces generated UUIDs in cache nodes and top-k sort metadata with numbered IDs in order of appearance. Repeated references keep the same ID. Quoted predicates and column names are not rewritten. Other changes to the plan text change the digest.
- No literal normalisation: `plan_fingerprint_normalized` is not set for text plans, even with `--normalize-plan-literals`.
- Text-fingerprinted rows are not `QueryPlanDAG` objects, so plan history and `compare --include-plans` still skip them. Old companions with `fingerprint_varied` or `fingerprint_variants` do not contain the earlier bodies. Seed intake refuses that history rather than attributing the last body to earlier iterations.

Databricks DataFrame mode runs inside the plan-capture phase: while a measured workload is active it only records the result frame per query and stream, and the explain round trips run after measurement, for successful rows only, with the same accounting as SQL capture.

The capability table is `PlanCaptureSupport` in `benchbox/core/dataframe/profiling.py`.
