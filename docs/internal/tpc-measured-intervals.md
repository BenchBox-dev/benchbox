---
title: TPC Measured Intervals
status: reference
owner: tpc-measured-intervals-reference-20261103
created: 2026-11-05
---

# TPC Measured Intervals

Every item that moves a timer boundary must update its row in this page in the same PR.

Every site in `tpch`, `tpcds`, `tpcdi` and `throughput` that starts or stops a measured interval, with clause, inside/outside and the tracker item owning any gap, as of this branch. Paths are under `benchbox/core/`; sites are named by symbol. Specs (paraphrased): TPC-H 3.0.1, TPC-DS 4.0.0, TPC-DI 1.1.0.

## Clauses

| Clause | Paraphrase |
|---|---|
| TPC-H 3.0.1 2.5.3.1 | Refresh input data may be supplied before the run, but RFs may not be pre-executed. |
| TPC-H 5.3.6.1 | Ts starts at the first query character of the first stream or the first RF request, whichever is first; it ends at the last output character of the last stream or the last RF commit with success, whichever is last. |
| TPC-H 5.3.6.2 | Ts is rounded up to the next 0.01 s. |
| TPC-H 5.3.7.2 | QI(i,s) runs from submission of the query's first character to submission of the next query's first character; for the last query, to the last output character received by the driver. |
| TPC-H 5.3.7.3 | RI(j,s) runs from the first character requesting the RF to the last transaction committed and success received. |
| TPC-H 5.3.7.5 | Intervals are rounded to the nearest 0.01 s; under 0.005 s becomes 0.01 s. |
| TPC-H 5.3.7.10 | Before the refresh stream, dbgen data may only be generated, permuted and relocated; formatting and database activity are timed. |
| TPC-H 5.3.2 | Two runs; the reported metric is the lower QphH. |
| TPC-H 5.4.1.4 | Power intervals under longest/1000 are raised to it. |
| TPC-DS 4.0.0 5.2.3 | Refresh data comes from dsdgen; dsdgen execution is not timed. |
| TPC-DS 5.2.5 | The refresh data set is loaded, and timed, as part of the refresh run. |
| TPC-DS 5.2.7 | Loading refresh data into a staging area is timed. |
| TPC-DS 7.4.5.1 | TPower runs from before the first query character of stream 0 to after the last output character of its last query. |
| TPC-DS 7.4.7.1, 7.4.7.2 | QD(s,i,t) runs from submission of the query's first character to the last output character with success, for power and throughput. |
| TPC-DS 7.4.7.3 to 7.4.7.5 | Throughput Test 1 runs from before the first query character of the first stream to after the last output character of the last stream. |
| TPC-DS 7.4.7.6 to 7.4.7.8 | Throughput Test 2 runs from a start time identical to the Data Maintenance Test 1 end time to after the last output character of its last stream. |
| TPC-DS 7.4.9.3 | Data Maintenance Test 1 ends at the end timestamp of the last function of its last refresh run. |
| TPC-DS 7.4.9.1 | DI(i,s) starts at the earliest of first submission of the function, first submission of the request to run it, or first read of its refresh data from outside the Database Location; it ends at the last output character plus success. |
| TPC-DS 7.4.2 | The tests run as database load, power, throughput 1, data maintenance 1, throughput 2, data maintenance 2. |
| TPC-DS 7.6.3 | QphDS@SF = floor(SF x Q / (T_PT x T_TT x T_DM x T_LD)^(1/4)) with Q = 99 x S, T_PT = T_Power x S, T_TT = TT1 + TT2, T_DM = DM1 + DM2, T_LD = 0.01 x S x T_load, all in decimal hours. |
| TPC-DI 1.1.0 1.2.2.1.1, 7.2.1.1.2 | Data generation and copying into the Staging Area are not timed. |
| TPC-DI 1.2.2.1.2 | Creating the warehouse database and tables is not timed. |
| TPC-DI 7.2.3.6 | The initialization phase is not timed. |
| TPC-DI 7.2.4.1, 7.2.4.3 | The Historical Load transforms Batch1 Source Data read from the Staging Area and is timed per 7.5.2. |
| TPC-DI 2.2.2.5, 7.2.4.3 | Parsing the XML source (`CustomerMgmt.xml`) is part of the Historical Load and is timed with it. |
| TPC-DI 7.2.5.4 | Each Incremental Update is timed per 7.5.3. |
| TPC-DI 7.3.3 to 7.3.7 | Data Visibility queries run on a separate session during the Incremental Updates, at no more than 300 s intervals; BenchBox schedules 60 s plus 5 s of lateness. |
| TPC-DI 7.4.2 | The batch validation query is included in the phase it runs in. |
| TPC-DI 7.5.1 to 7.5.3 | Phase times are differences of completion timestamps from the PCR records in `DImessages`. |
| TPC-DI 7.5.3.3, 7.1.1 | An Incremental Update above 3600 s makes the run not valid; the metric floors each update time at 1800 s. |
| TPC-DI 1.2.2.4 | The automated audit phase is not timed. |

## Recorded decision

The accepted locality ADR amendment "Round Trip Removed and Platform Timings", item 6: timers measure only the query; adapters move tag setup, stats lookups, validation, plan capture and power-test query generation out of the timer; runs record `run.timing_method` and are compared and ranked within one method. The ADR moved to the site repository in #3545; earlier text: `docs/development/adr/adr-client-link-locality-disclosure.md` at `e4a8a09091^`.

- Query generation: out of the timer for TPC-H and TPC-DS power (`power-test-times-query-generation-20261031`; earlier versions include it), TPC-H throughput (pre-generated) and TPC-DS throughput (always pre-generated; F3 resolved).
- Fetch timing (owner decision 2026-11-06, `fetch-timing-contract-decision-20261103`): full result receipt stays inside every query interval whether the driver returns rows or Arrow; Arrow-to-rows conversion for digests and validation is excluded: the runners at H1, H5 and the TPC-DS power and throughput query sites subtract the conversion time that `ConversionClock` collected during the interval. Results record `queries[].fetch_mode` and `run.fetch_mode` (rows|arrow|mixed), and comparison, regression detection and rankings work within one fetch mode only; mixed modes are refused. Delivered by `perf-arrow-aware-result-capture-20261030`. Arrow is the default only where a rows-versus-Arrow digest parity run over the 22 TPC-H queries at SF 0.01 passed: DuckDB, DataFusion, GizmoSQL and chDB (`clickhouse` local mode, locked chDB 4.1.6 on Linux aarch64 and chDB 3.7.2 on macOS arm64: 22 of 22 identical on both; the rows path used to convert the Arrow result through pandas, which turned the NULL of Q17's empty aggregate into NaN, and now builds rows straight from the Arrow table). DataFusion `rows` mode builds Python tuples from the collected record batches inside the interval and subtracts no conversion time; through BenchBox 0.6.1 it delivered the Arrow result under the `rows` label and subtracted the conversion, so older DataFusion rows-mode timings are not comparable with newer ones. Its Arrow mode is unchanged. ClickHouse server stays on rows. Cloud adapters stay on rows until `perf-arrow-fetch-cloud-adapters-20261107` runs parity against live services. The InfluxDB FlightSQL path builds rows column-wise and has no Arrow switch.
- Timer scope (delivered by `result-schema-2-4-producer-20261022`): validation, digests, tag and session setup, statistics and history lookups and per-query plan capture run under `outside_query_timer()` (`results/timer_scope.py`), which records the excluded time on the active `ConversionClock`; the runners above subtract it exactly like conversion time, and adapters keep their own timers around the query request and full result receipt only. An adapter declares `timing_method = 2` only after its per-query paths meet this scope and carry `request_count` and `result_bytes`; every other adapter records `run.timing_method` 1. Compare, report, rankings and publication group by timing method and refuse to mix them.
- Adapter preparation: the Athena, CedarDB, ClickHouse, Databricks, DuckDB, Hardcharger, Presto/Trino, Redshift and Snowflake SQL adapters run query text rewriting, statement splitting, settings resolution, cursor creation, cleanup of an earlier unfinished result and transaction-state reads under `outside_query_timer()`. The drivers own the query interval: it still opens before `set_query_context`, closes after `commit` and contains the request and full result receipt. Power@Size uses these intervals, so it excludes the preparation; a stream window does not subtract it, so Throughput@Size still contains it. Method 2 results recorded before this boundary contain the DuckDB, ClickHouse and CedarDB rewrites, the Athena, Redshift and Snowflake cursor creation and the Hardcharger session setup inside each driver interval. Stored results are not rewritten.
- Failed queries: each of the four drivers stops its `ConversionClock` in a `finally` block, so a failed or interrupted query cannot absorb time excluded from a later query.

## Sites

Deviation column: tracker item id, `none`, `K<n>` (known deviations) or `F<n>` (finding without a tracker owner).

### TPC-H

| # | File and symbol | Clause | Inside | Outside | Deviation |
|---|---|---|---|---|---|
| H1 | `tpch/power_test.py` `TPCHPowerTest._run_queries` | 5.3.7.2 | `set_query_context`, reference-seed context, `execute`, platform-result check and metadata, result receipt in rows or Arrow (`fetch_mode`), result-count lookup (`cursor_result_count`), `commit` | Generation and translation (`_preflight_validate_generation`; a cache miss in `_generate_query` runs before `query_start`); result digest (after `elapsed_seconds`); loop bookkeeping | K1; K7; K8 (delivered here: generation now precedes the timer) |
| H2 | `tpch/power_test.py` `TPCHPowerTest._execute_refresh_function` | 5.3.7.3, 5.3.7.10, 2.5.3.1 | `BEGIN`, reading and parsing `orders.tbl.uN`, `lineitem.tbl.uN` or the delete keys, the RF1 insert (native reader or batched `INSERT ... VALUES`, see Refresh path) or `DELETE` (RF2), `COMMIT`; ms duration, 1 ms floor | Connection open; `generate_refresh_update_sets`; `capture_rf2_baseline` (RF2 only, run before the timer starts: the delete-key counts and the table totals, read from ORDERS, LINEITEM and the delete-key file), `verify_rf2_deletes`, `check_rf1_applied` and `check_rf2_applied` (database reads, run after the timer stops, so no check read of the update-set files precedes the timer start for RF1) | `tpch-refresh-checks-timing-per-decision-20261103` (checks after the timer; a failed check fails the function and names the update set and the reload); `perf-tpch-rf1-bulk-load-20261031` (delivered in #3948 for DuckDB and PostgreSQL); K2; the RF2 over-delete baseline (`capture_rf2_baseline`) is a deliberate deviation: it needs the pre-delete image, so its reads run before the timer and can leave the deleted keys' pages cache-warm, as the preceding queries already do |
| H3 | `tpch/power_test.py` `TPCHPowerTest.run` | none (Power@Size uses QI and RI only) | Preflight, both refresh connections and functions, all queries, teardown as `total_time` | n/a | none |
| H4 | `tpch/throughput_test.py` `TPCHThroughputTest._execute_stream` (window) with `throughput/runner.py` `StreamRunner.compute_metrics` | 5.3.6.1 | Starts after `connection_factory()` returns, ends in `finally` before `close()`; Ts is earliest start to latest end over all streams | Connection open and close; `_pregenerate_stream_queries` | K4 |
| H5 | `tpch/throughput_test.py` `TPCHThroughputTest._execute_stream` (per query) | 5.3.7.2 | `_resolve_query_text` (lookup), `set_query_context` (query id, stream id and seed), `execute`, platform-result check and metadata, `commit`, `cursor_result_count` | Generation (a stored error is re-raised inside the timer) | K1; K7; `fetch-timing-contract-decision-20261103` (count follows `commit`, unlike power) |
| H6 | `tpch/throughput_test.py` `TPCHThroughputTest._execute_refresh_stream` | 5.3.6.1 | `start_monotonic` after `refresh_connection_factory()` returns (connection setup outside); `end_monotonic` in `finally` before `close()`; feeds Ts | Connection open and close; update-set generation (`_prepare_refresh_sets`); `_check_refresh_postconditions` (RF1 and RF2 checks for every update set, run after the refresh stream's `end_monotonic` and the query streams, so Ts contains no check) | `tpch-refresh-stream-window-excludes-connect-20261103` (delivered in #3948); K4 |
| H7 | `tpch/throughput_test.py` `TPCHThroughputTest._execute_refresh_function` | 5.3.7.3, 5.3.7.10 | As H2 (apply only; row counts are returned in the evidence) | As H2; the RF1 and RF2 checks, including the RF2 over-delete totals, run in H6's `_check_refresh_postconditions`; the RF2 baselines (`capture_rf2_baseline`) are read before the throughput interval starts, and on drivers that report no delete count (ClickHouse Local) `rf2_precount` takes the RF2 row counts from those baselines, so no count query runs inside the refresh stream | `tpch-refresh-checks-timing-per-decision-20261103`; `perf-tpch-rf1-bulk-load-20261031`; K2 |
| H8 | `tpch/throughput_test.py` `TPCHThroughputTest.run` | 5.3.6.1 | `start_time` after pre-generation; used only when no stream interval exists, and for the error-path `total_time` | n/a | none; Ts comes from H4 and H6 |
| H9 | `tpch/maintenance_test.py` `TPCHMaintenanceTest._execute_rf1`, `_execute_rf2` | 5.3.7.3, 5.3.7.10 | As H2; the `finally` clock read only closes a failed interval | Per-function connect and close; `capture_rf2_baseline` (before the timer starts), `verify_rf2_deletes`, `check_rf1_applied` and `check_rf2_applied` (after the timer stops); generation in `run_maintenance_test` | `tpch-refresh-checks-timing-per-decision-20261103` (third site); `perf-tpch-rf1-bulk-load-20261031`; K2; same deliberate RF2 baseline deviation as H2 |
| H10 | `tpch/maintenance_test.py` `TPCHMaintenanceTest.run_maintenance_test`, `_run_maintenance_pairs`, `_finish_maintenance_test` | none (RFs exist only inside power and throughput) | All pairs: connects, functions, post-timer checks, closes, `time.sleep` pauses as `total_time` | n/a | none |
| H11 | `tpch/official_benchmark.py` `TPCHOfficialBenchmark.run_official_benchmark` | none | Whole run wall time | n/a | none; K5 |

### TPC-DS

| # | File and symbol | Clause | Inside | Outside | Deviation |
|---|---|---|---|---|---|
| D1 | `tpcds/power_test.py` `TPCDSPowerTest._execute_one_query` | 7.4.7.1, 7.4.7.2 | `set_query_context`, reference-seed context, `execute`, platform-result check and metadata, result receipt in rows or Arrow (`fetch_mode`), result-count lookup (`cursor_result_count`), `commit` | dsqgen generation and translation (`_preflight_validate_generation`; a miss in `_generate_query` runs before `query_start`) | K1; K7; K8 (delivered here) |
| D2 | `tpcds/power_test.py` `TPCDSPowerTest.run`, `_finalize_power_metrics` | 7.4.5.1 | `start_time` at the top of `run`: stream building, preflight, connection open and close are inside `total_time` | Nothing; TPower starts only before the first query | F2 |
| D3 | `tpcds/throughput_test.py` `TPCDSThroughputTest._execute_stream` (window) with `StreamRunner.compute_metrics` | 7.4.7.3 to 7.4.7.8 | Each stream starts after `connection_factory()` and ends in `finally` before close. Throughput Test 1: earliest stream start to latest stream end. Throughput Test 2 of the spec-order sequence: `start_boundary`, the latest function end of Data Maintenance Test 1, to latest stream end, so that test also contains the last function's row-count reads and staging cleanup, the integrity check, `_pregenerate_stream_queries` and connection open. The recorded start timestamp is that function's `ended_at`, read together with the monotonic end that the score uses | Throughput Test 1: connection open and close, `_pregenerate_stream_queries`. Throughput Test 2: connection close | None (F3 resolved) |
| D4 | `tpcds/throughput_test.py` `TPCDSThroughputTest._execute_single_query` | 7.4.7.1 | Pre-generated text lookup, `set_query_context`, `execute`, platform-result check, `cursor_result_count`, `commit`, metadata propagation | Generation and translation | K1; K7; `fetch-timing-contract-decision-20261103` |
| D5 | `tpcds/throughput_test.py` `TPCDSThroughputTest.run` | 7.4.7.3 | `start_time` at the top; used only when no stream interval exists, and for the error-path `total_time` | n/a | none |
| D6 | `tpcds/maintenance_test.py` `TPCDSMaintenanceTest._execute_function` | 7.4.9.1, 5.2.3, 5.2.5, 5.2.7 | Staging table creation, the generic load of the function's dsdgen refresh files, `BEGIN`, the function's set-based statements and `COMMIT`; the interval starts at or before the load's first read of the refresh file (the delete guard's separate read of the delete-range rows happens before the interval, see Outside) | dsdgen generation of every refresh set (`generate_refresh_sets`, before the first interval), connection open, the row-count reads before and after, the pre-delete predicate counts (`_expected_removals`, run before the interval against the refresh file's rows inlined as a derived table, compared with the row deltas after the interval), staging cleanup, connection close | `tpcds-maintenance-dsdgen-refresh-data-20261103` (delivered here; method `dsdgen_refresh_sets`, so timings from the earlier synthetic-row method are not comparable); `tpcds-maintenance-data-source-decision-20261103`; the delete over-count guard (`_expected_removals`) is a deliberate deviation: it needs the pre-delete image, so its reads run before the interval and can leave the delete predicate's pages cache-warm, as the preceding power and throughput runs already do |
| D7 | `tpcds/maintenance_test.py` `TPCDSMaintenanceTest.run`, `_finalize` | 7.4.9.2 (DI(s)) | No clock read: `total_time` runs from the earliest function start to the latest function end across the refresh runs | dsdgen generation; `validate_data_integrity` after the last function | `tpcds-maintenance-dsdgen-refresh-data-20261103` (delivered here; the clock reads in `run` and the finalizer were removed) |
| D8 | `tpcds/official_benchmark.py` `TPCDSOfficialBenchmark.run_official_benchmark` | none | Whole run wall time | n/a | none; F6 |
| D10 | `tpcds/benchmark/runner.py` `TPCDSBenchmark.run_power_test` | 7.4.5.1 | No clock read: it delegates to `TPCDSPowerTest` (D1, D2). `total_time` runs from the first query start to the last query end of the measured stream; Power@Size is the geometric-mean metric of D2 | dsqgen generation and translation, the warm-up stream | none (F4 resolved) |
| D11 | `tpcds/benchmark/runner.py` `TPCDSBenchmark.run_official_benchmark`, `_finalize_benchmark_result`, `run_throughput_test`, `_aggregate_stream_results` | none | Wall-clock spans of the legacy run, routed throughput wrapper (reports `routed.total_time`) and stream aggregate | n/a | none |

### TPC-DI

| # | File and symbol | Clause | Inside | Outside | Deviation |
|---|---|---|---|---|---|
| I1 | `tpcdi/phases.py` `complete_phase` | 7.4.2, 7.5.1 to 7.5.3 | Appendix B validation, then `mono_time()` taken once the validation statements committed; the PCR timestamp is read back for the record | Initialization (batch 0) interval start only | F8 |
| I2 | `tpcdi/platform_power.py` `execute_tpcdi_power_test`, `timed_row` | 7.5.2, 7.5.3, 7.2.5.4 | `TDI_HISTORICAL` = historical completion minus initialization completion; `TDI_INCREMENTAL_1` = update 1 completion minus historical completion; `TDI_INCREMENTAL_2` = update 2 completion minus update 1 completion, all read from the monotonic clock | Opening the visibility session, the audit | F8 |
| I3 | `tpcdi/visibility.py` `VisibilityRunner` | 7.3.3 to 7.3.7, 7.2.6.5 | Visibility_1 at the start of update 1, Visibility_2 every 60 s and at the update boundary, on a second session; gaps are start to start in `mono_time()` and are late above 65 s | Queries inside the update intervals are not subtracted from them; the final Visibility_1 at the audit start | none |
| I4 | `tpcdi/validity.py` `evaluate_validity`, `incremental_timings`; `tpcdi/metric.py` `compute_metric` | 7.1.1, 7.2.2, 7.5.3.3 | `reported = ceil(elapsed x 10) / 10`; an update above 3600 s makes the run not valid and gives no metric; under 1800 s is flagged and its throughput uses 1800 s | Wall clocks (used for event timestamps only) | none |
| I5 | `tpcdi/etl/staging.py` `load_batch`; `tpcdi/xml_client.py` `parse` | 2.2.2.5, 7.2.3.6, 7.2.4.3 | Parsing `CustomerMgmt.xml` with BenchBox's XML reader and loading the parsed rows in the historical ingest step | Nothing | none; departure `xml-parsed-in-the-timed-load` |
| I6 | `tpcdi/audit.py` `load_audit_table`, `run_audit`; `tpcdi/benchmark.py` `complete_power_test` | 1.2.2.4, 7.4.2 | Nothing | Loading the audit table, the answer-key recount, the audit queries and the final visibility query | none |

## Not a measured interval

Clock readers that define no specification interval, listed so the grep count reconciles (`datetime.now()` labels aside).

| File and symbol | Reason |
|---|---|
| `tpcds/power_test.py` `TPCDSPowerTest._execute_query` | No caller on the `run` path (unit tests only); `run` uses D1. |
| `tpcds/qualification/runner.py` `worker`, `supervise`, `main` | Qualification harness elapsed reporting and deadlines. |

Coverage: 90 clock call sites (`mono_time()`, `elapsed_seconds()`, `time.time()`, excluding imports and helper definitions) in 39 file-and-symbol pairs. 73 sites in 32 symbols are covered by the 23 rows with a counted call site (H1 to H11, D1 to D6, D8, D11, I1 to I4; D7 and D10 read no clock; `TPCHThroughputTest._execute_stream` splits across H4 and H5). The other 10 sites in 4 symbols are in the table above. The remaining 7 sites in 3 symbols (`tpcdi/sources/staging.py` `generate`, `tpcdi/etl/staging.py` `run_step`, `tpch/dataframe_refresh.py` `execute_refresh_function`) have no row yet.

## QphDS@Size

TPC-DS 4.0.0 clauses 7.4.2, 7.4.6 to 7.4.9 and 7.6.3. A run that executes the `power`, `throughput` and `maintenance` phases of TPC-DS together runs them in the specified order: database load, Power Test, Throughput Test 1, Data Maintenance Test 1, Throughput Test 2, Data Maintenance Test 2. With S query streams, Throughput Test 1 runs streams 1 to S and Throughput Test 2 runs streams S+1 to 2S. Each Data Maintenance Test runs S/2 refresh runs: Test 1 uses refresh sets 1 to S/2 and Test 2 uses the next S/2 sets (the first set follows `tpcds_refresh_first_set`).

QphDS@Size = floor(SF x Q / (T_PT x T_TT x T_DM x T_LD)^(1/4)), where:

- SF is the scale factor and Q = 99 x S.
- T_PT = T_Power x S (clause 7.6.3). T_Power is the Power Test elapsed interval of clause 7.4.5.1, from the earliest recorded query start to the latest recorded query end of the power stream (monotonic clock; the end is the actual completion, so work excluded from a query time still counts here, whichever query it belongs to), not `TPCDSPowerTest.total_time` (F2: that includes stream construction, preflight generation and connection open and close). When a query lacks a recorded start or end the metric is withheld.
- T_TT = TT1 + TT2, the elapsed times of Throughput Test 1 and 2. TT2 starts at the Data Maintenance Test 1 end time (clause 7.4.7.7).
- T_DM = DM1 + DM2, the elapsed times of Data Maintenance Test 1 and 2.
- T_LD = 0.01 x S x T_load, with T_load the sum of the table creation, data loading, statistics gathering, post-load maintenance and merge settle durations captured in the same run.
- Every term is in decimal hours.

Official-export rule: `qphds_at_size` is exported in `summary.tpc_metrics` only when every input is valid: official compliance class (scale factor 1 or more, no query subset, no failed query), S an even number of at least 4, a Power Test that ran all 99 queries, two successful Throughput Tests with the stream numbers above and no outstanding stream work, two successful Data Maintenance Tests with S/2 refresh runs each and consecutive refresh sets, and a database load of this run (`setup.database_reused` false) with captured, successful, positive-duration load-side phases. Outstanding streams from either throughput test stop every later throughput and maintenance test of the run. When any input is missing or invalid the export carries `qphds_unavailable`, the list of reasons, and no `qphds_at_size`. The exported `qphds_terms` hold Q and the four terms in hours.

`benchbox metrics qphh` does not compute QphDS@Size, because it needs the load time and both throughput and maintenance tests of a single run.

### Verified full-sequence run

The full sequence (load, Power Test, Throughput Test 1, Data Maintenance Test 1, Throughput Test 2, Data Maintenance Test 2) was run end to end on DuckDB at scale factor 1 with the `notuning` configuration (no enforced primary keys, so the maintenance key guard does not refuse):

```
benchbox run --official --platform duckdb --benchmark tpcds --scale 1 --concurrency 4 \
  --phases generate,load,power,throughput,maintenance --output <dir>
```

The run exported `qphds_at_size` = 348518 with `power_at_size` 158541.6 and `throughput_at_size` 145846.1. Each term traces to its phase in the result: T_PT = 4 x `phases.power_test.duration_ms` (3612 ms), T_TT = `throughput_test` (9774 ms) + `throughput_test_2` (12200 ms), T_DM = `maintenance_test` (1547 ms) + `maintenance_test_2` (1500 ms), T_LD = 0.04 x (`schema_creation` 84 ms + `data_loading` 7151 ms), Q = 99 x 4 = 396. `throughput_test_2` includes the interval between the Data Maintenance Test 1 end and the first stream's start.

The same command repeated against the database the first run left behind reuses the load: the Power, Throughput and Maintenance phases still run, but `data_loading` reports 0 ms and the export withholds the metric with `qphds_unavailable` reading "database load was reused, so its time was not measured in this run" and "database load elapsed time is missing or not positive". Without `--concurrency` the run uses 2 streams and the export withholds the metric with "stream count must be an even number of at least 4; got 2". Delete the database file under `benchmark_runs/databases/` before a run that must export the metric.

## Known deviations

| ID | Deviation | Status |
|---|---|---|
| K1 | A query interval ends after `commit` and the result-count fetch, not at submission of the next query (TPC-H 5.3.7.2, which also ends the last query at the last output character); the gap between queries (result digest, loop bookkeeping) belongs to no interval. TPC-DS 7.4.7.1 ends at the last output character, so only commit and fetch order differ. | No tracker item (F1) |
| K2 | Intervals are not rounded to 0.01 s (5.3.7.5); refresh durations are whole ms (1 ms floor) and enter Power@Size as `max(0.001, ms / 1000)`. | Not implemented; recorded by `tpch-refresh-functions-in-power-and-throughput` (done, PR #3004) |
| K3 | No 1000x clamp (5.4.1.4); `TPCMetricsCalculator.calculate_power_at_size` takes the geometric mean of raw times. | Same item |
| K4 | Ts is not rounded up to 0.01 s (5.3.6.2); `StreamRunner.compute_metrics` uses the raw span. | Same item |
| K5 | No two-run rule (5.3.2); one power and one throughput phase are reported. | Same item |
| K6 | Per-query ms is exported at 7 significant digits (`_round_query_ms_for_export`, `results/schema.py`); aggregate stats keep 0.1 ms; earlier bundles carry 0.1 ms. Export precision, not a boundary. | `derived-power-export-rounding-20261017` (delivered here) |
| K7 | Adapters that still record `run.timing_method` 1 keep unaudited work inside the per-query timer; `net_estimate_status` is never `eligible` until an adapter passes conformance. | `result-schema-2-4-producer-20261022` (delivered here) |
| K8 | Power-test query generation used to run inside the per-query timer and now precedes it; earlier runs are not comparable. | `power-test-times-query-generation-20261031` (delivered here); follow-up `perf-smoke-rebaseline-after-power-query-generation-20261103` |
| K9 | Kit refresh keys overlap base keys. The bundled TPC-DS 4.0.0 `dsdgen` binary numbers `s_purchase`, `s_catalog_order` and `s_web_order` ids from 1 in every refresh set (SF0.01 catalog orders 1 to 8 in sets 1, 2 and 3, against a base maximum of 1600; SF1 and SF10 also start at 1). The 4.0.0 source is not available here, so the cause is identified from the public `gregrahn/tpcds-kit` source, whose behaviour matches: in `tools/scaling.c`, `setUpdateScaling` writes the refresh key base to `arRowcount[nTable].kNextInsertValue`, but `getUpdateBase(nTable)` reads `arRowcount[nTable - S_BRAND].kNextInsertValue`, an unrelated slot that stays 0. The `nTable - S_BRAND` offset belongs to the separate `s_tdef_funcs` array (`tools/tdef_functions.c`), not to `arRowcount`, whose slots `mkheader.c` numbers for every table. BenchBox keeps the kit's keys unchanged, so maintenance cannot run against enforced primary keys: it refuses on DuckDB, PostgreSQL and SQLite when a maintenance target table carries a primary key, naming the tables and the `--tuning notuning` way out; Snowflake declares primary keys as informational constraints that it does not enforce, so it runs; SingleStore runs the 11 functions and has no primary-key probe. DF returns deletes match in-range sales on order or ticket number plus item, so returns of out-of-range orders that share a number survive. | Owner decision 2026-11-06 on `tpcds-maintenance-dsdgen-refresh-data-20261103`; reporting the kit bug upstream is optional |
| K10 | Each Data Maintenance Test is the span from the earliest function start to the latest function end (F5 applies). Throughput Test 2 starts at the Data Maintenance Test 1 end time (7.4.7.7, D3). From result schema 2.18, `summary.tpc_metrics.throughput_test_2_start` = `maintenance_test_end` records this. The gaps before Throughput Test 1, Data Maintenance Test 1 and Data Maintenance Test 2 belong to no elapsed time that enters QphDS@Size. Earlier results start Throughput Test 2 at its first stream, so their `throughput_test_2` duration, its Throughput@Size and QphDS@Size leave out the gap, carry no such marker and are not comparable with later ones. | No tracker item |

Cost, not a deviation: `perf-tpch-rf1-bulk-load-20261031` (batched `INSERT ... VALUES`). Decisions that move a boundary: `tpch-refresh-checks-timing-per-decision-20261103` (H2, H7, H9), `fetch-timing-contract-decision-20261103` (per-query sites), `tpcds-maintenance-data-source-decision-20261103`, `tpcds-maintenance-dsdgen-refresh-data-20261103` (D6).

## Findings with no tracker owner

| ID | Finding |
|---|---|
| F1 | K1 has no tracker owner. |
| F2 | `TPCDSPowerTest.run` `total_time` runs from before stream construction and preflight to after the connection closes; Power@Size is unaffected, but it is not 7.4.5.1 TPower. |
| F3 | Resolved: `tpcds/throughput_test.py` always pre-generates every stream with `_pregenerate_stream_queries` before any stream window opens. The fallback that built and generated stream queries inside the window is removed. |
| F4 | Resolved: `TPCDSBenchmark.run_power_test` delegates to `TPCDSPowerTest`, and `PlatformAdapter.run_power_test` runs the same path as `benchbox run --phases power`. The separate loop that timed `get_query` inside the interval and computed Power@Size from whole-run elapsed time is removed. |
| F5 | TPC-DS maintenance `total_time` runs from the first function start to the last function end, so it includes the per-function connect, row-count reads and staging cleanup between intervals. |
| F6 | `TPCDSOfficialBenchmark.run_official_benchmark` runs power, throughput and maintenance once each; 7.4.6.2 and 7.4.7.6 to 7.4.7.8 put Throughput Test 2 after Data Maintenance Test 1; not modelled. |
| F8 | TPC-DI 7.5.1 to 7.5.3 take phase times from PCR records in `DImessages`; Appendix B writes them and BenchBox stores each timestamp in the phase record and in the result block (`timing.completion_records`) as audit evidence, but the durations come from the monotonic clock read when the validation committed (I1), because wall clocks can step. The two sources can differ, so the result records both. |

## Refresh path

The refresh stream window and RF1 ingest rows (H2, H6, H7, H9) describe the code after #3948. RF1 uses a native reader where the adapter provides one (DuckDB `INSERT ... SELECT FROM read_csv`, PostgreSQL `COPY FROM STDIN`, SingleStore `LOAD DATA LOCAL INFILE`) and batched `INSERT ... VALUES` elsewhere (DuckLake and SQLite among them). SingleStore sends the dbgen `orders.tbl.uN` and `lineitem.tbl.uN` files straight to `LOAD DATA LOCAL INFILE` inside the RF1 transaction, so file reading, parsing and the load all fall between the timer marks; the server rejects bad rows except that it silently turns non-numeric DECIMAL text into 0.00, so the statement routes DECIMAL columns through `SET col = IF(@col REGEXP <decimal pattern>, @col, 1e30)` to make the server abort on them (live checks in `tests/integration/platforms/test_singlestore_live.py`, marker `live_singlestore`: per-column parity with the VALUES path at SF0.01 and an injected bad decimal that leaves no rows). Owners: `tpch-refresh-stream-window-excludes-connect-20261103`, `perf-tpch-rf1-bulk-load-20261031`.

### Adapters without transactions

An adapter that sets `supports_refresh_transactions = False` (ClickHouse Local) runs every TPC-H refresh function and TPC-DS maintenance function without `BEGIN`, `COMMIT` or `ROLLBACK`: the H2, H7, H9 and D6 intervals contain the statements only. Each step is recorded with `transactional: false` in `phases.power_test.refresh_functions`, in the `refresh_stream` function results and in `phases.maintenance_test.operations`. A failed step cannot be rolled back, so the database needs a reload before the update set is applied again, and a concurrent query stream can see a half-applied refresh. An adapter that sets `reports_refresh_delete_counts = False` (ClickHouse Local) gets its RF2 deleted-row counts from `SELECT COUNT(*)` on the delete keys, taken once for all chunks before the RF2 timer starts; the H2, H7 and H9 intervals contain the deletes only. ClickHouse Local RF1 and the TPC-DS staging load use `INSERT ... SELECT FROM file(..., 'CSV', ...)`, and its three TPC-DS returns deletes use an uncorrelated tuple `IN` subquery in place of the correlated `EXISTS` that chDB rejects.
