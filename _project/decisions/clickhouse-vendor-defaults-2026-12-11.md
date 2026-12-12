# ClickHouse runs use vendor defaults

Date: 2026-12-11
Status: Decided by the owner on 2026-12-11.

## Context

BenchBox measures performance differences between platforms and between
versions of one platform. A harness setting that changes how ClickHouse plans or
executes a query changes the number BenchBox publishes, so it can hide the very
difference the benchmark exists to show.

Before this decision the ClickHouse harness applied per-statement settings to
TPC-H Q21, Data Vault Q5 and Q21 and TPC-Havoc 5_v8 (`join_algorithm`,
`grace_hash_join_initial_buckets`) and, from #4987, pinned
`query_plan_optimize_join_order_limit = 0` for Data Vault Q5. The pin bought speed
on ClickHouse 26.8 and hid a join-ordering regression in the engine. The older
overrides rested on measurements taken on engine versions and memory limits that
no gate uses any more.

## Decision

1. ClickHouse runs use the vendor defaults of the engine version in use.
2. The harness deviates from a vendor default only when:
   - SQL correctness or syntax requires it, as with `join_use_nulls` and
     `joined_subquery_requires_alias`; or
   - a measurement shows the query cannot complete at all within the documented
     budget: 8 GiB of engine memory and the 1200 s UAT cell.
3. Every deviation is version-scoped. It names the engine version it was measured
   on and the evidence for it, a test fails when the pinned image or locked chDB
   version moves past that version, and the applied-settings ledger records it in
   the result.
4. Speed is never a reason. A query that is slower at defaults but still fits the
   cell stays at defaults, and the slowdown is a result. #4987 is the example: it
   kept Data Vault Q5 inside the cell by overriding the optimizer.
5. `max_threads` is no longer set, so ClickHouse chooses it. `max_threads`,
   `max_memory_usage` (8GB) and `max_execution_time` (300 s) are platform options.
6. Users can opt into the former overrides through tuning configs, per session
   and per query.
7. `join_use_nulls`, `joined_subquery_requires_alias`, the cache-hygiene settings
   and the correlated-subquery setting stay.
8. If Data Vault SF1 on clickhouse-server no longer fits the 1200 s cell at
   defaults, the fallback is a measured runtime-envelope prune of that single cell
   in `tests/uat/compatibility.py`, with a restoration item and an upstream report.
   The cell timeout and memory limit are never raised.

## Evidence

Measurements at vendor defaults on the GitHub-hosted runner shape (4 vCPU,
12g container) are in
`_project/analysis/clickhouse-tuning-evidence-sf1/cells/clickhouse-defaults-26.8-gha.md`.
With `max_threads` left to the engine, Data Vault SF1 on clickhouse-server
finished its UAT cell in 505.4 s (run 48910171502), so the fallback in point 8
is not used.

The Data Vault Q5 join-order slowdown is reported upstream as
https://github.com/ClickHouse/ClickHouse/issues/140281.
