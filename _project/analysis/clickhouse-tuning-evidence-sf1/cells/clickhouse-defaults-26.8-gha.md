# ClickHouse join overrides at vendor defaults

## Re-measured with `max_threads` unset

The runs in the sections further down set `max_threads` 8 on the server and 4
on chDB, because the harness still set them. These runs on commit
e552ff863ae542af0e82125e2f3f0b0aeaa7a6f4 leave `max_threads` to the engine,
with `max_memory_usage` 8GB and `max_execution_time` 300 s. GitHub-hosted
ubuntu-latest, 4 vCPU (Intel Xeon 6973P-C), ClickHouse 26.8.46.6 under 12g with
0 OOM kills, chDB 4.5.0. Server cells: 9 timed rounds and 1 warm-up per arm.
Every run in this file also had `enable_optimize_predicate_expression=1` set by
the harness on each session (removed in #5043), so none of them is a pure
vendor-default baseline.

| Query | Engine | Result | Rows | Peak memory | Median | Run |
|---|---|---|---|---|---|---|
| Data Vault SF1 Q5 | 26.8.46.6 | pass, 20 of 20 | 5 | 2.01 GiB | 50.8 s | 48910175065 |
| Data Vault SF1 Q21 | 26.8.46.6 | pass, 20 of 20 | 100 | 0.34 to 1.06 GiB | 0.8 s | 48910175065 |
| TPC-H SF1 Q21 | 26.8.46.6 | pass, 20 of 20 | 100 | 0.07 GiB | 0.15 s | 48910175065 |
| TPC-Havoc SF1 5_v8 | chDB 4.5.0 | pass, 4 of 4 | 5 | 3.49 GiB process peak | 1.6 s | 48910178393 |

Data Vault Q5 single runs from the fresh sweep client (against the notuning database, without BenchBox adapter session settings): 51.0 s with the join-order
limit unset (the server default; the sweep did not record its value), 4.1 s at 0 and 0.4 s at 16.

UAT cells at SF1 with the 1200 s limit, run 48910171502. These are the five
measurement-workflow cells below on one GitHub-hosted runner, not the scheduled
trunk UAT, and they cover no other benchmark or deployment:

| Platform | Benchmark | Status | Wall time |
|---|---|---|---|
| clickhouse-server | datavault | passed | 505.4 s |
| clickhouse-server | tpch | passed | 28.5 s |
| clickhouse-server | tpchavoc | passed | 463.9 s |
| clickhouse-local | tpchavoc | passed | 299.5 s |
| clickhouse-local | tpch | passed | 32.9 s |

The verdicts below do not change: every override stays REMOVE.

## First measurement, `max_threads` set by the harness

Decision gate for the harness statement settings in
`benchbox/platforms/clickhouse/statement_settings.py`, measured with the table
empty (vendor defaults apart from the session budget: `max_memory_usage` 8GB,
`max_execution_time` 300 s, `max_threads` 8 on the server).

## Setup

| Item | Value |
|---|---|
| Host | GitHub-hosted ubuntu-latest, 4 vCPU (AMD EPYC 7763), 16 GB RAM |
| Server | ClickHouse 26.8.46.6, pinned image `ghcr.io/benchbox-dev/clickhouse@sha256:e49863ded96abdc0545bcd0320c1b99c979c18f27915eb6519a5546760d24cb9` (the project mirror of `clickhouse/clickhouse-server` 26.8.46.6, pulled with tag `26.8` and this digest by `CLICKHOUSE_IMAGE` in `measurement.yml`), container memory limit 12g (`memory.max` 12884901888), 0 OOM kills |
| Session overrides | `enable_optimize_predicate_expression=1`, set by the harness on every session |
| Embedded | chDB 4.5.0 (ClickHouse 26.11.1) |
| Server run | measurement.yml cell `clickhouse-defaults`, run 48808640736, commit 7ec4963a62f2943321e7735898d3c088f4bfa415 |
| Embedded run | measurement.yml cell `clickhouse-chdb-defaults`, run 48815403037, commit 36611acf824718396a836df343293f521a8850a9 |
| Method | Server: 7 timed rounds and 1 warm-up in two notuning arms, per-query timeout 300 s. Embedded: BenchBox CLI power phase, 4 executions |

## Verdicts at vendor defaults

| Query | Override at harness | Engine | Result | Rows | Peak memory | Seconds (median) | Error | Decision |
|---|---|---|---|---|---|---|---|---|
| Data Vault SF1 Q5 | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8`, `query_plan_optimize_join_order_limit=0` | 26.8.46.6 | pass, 16 of 16 | 5 | 2.06 GiB | 88.0 | none | REMOVE |
| Data Vault SF1 Q21 | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | 26.8.46.6 | pass, 16 of 16 | 100 | 0.36 to 1.07 GiB | 1.0 | none | REMOVE |
| TPC-H SF1 Q21 | `join_algorithm=hash` | 26.8.46.6 | pass, 16 of 16 | 100 | 0.07 GiB | 0.2 | none | REMOVE |
| TPC-Havoc SF1 5_v8 | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | chDB 4.5.0 | pass, 4 of 4 | 5 | 2.93 GiB process peak (load and run) | 1.3 | none | REMOVE |

No query failed with Code 241 or any other error, so no override is kept. Speed
differences alone are REMOVE.

The Data Vault Q5 median at defaults is 88.0 s on this runner shape (N 88.0 s,
N2 88.2 s, ratio 1.002), inside the 300 s query budget.

## Harness override history by deployment and variant

| Benchmark / Query | Deployment | `v0.5.1` | `#4987` (`ae37c0867c`) | `#5001` (`66fb8cce79`) |
|---|---|---|---|---|
| TPC-Havoc `5_v7` | `clickhouse-local` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | vendor default (removed earlier) | vendor default |
| TPC-Havoc `5_v8` | `clickhouse-local` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | vendor default |
| TPC-H Q21 | `clickhouse-server` | `join_algorithm=hash` | `join_algorithm=hash` | vendor default |
| Data Vault Q5 | `clickhouse-server` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8`, `query_plan_optimize_join_order_limit=0` | vendor default |
| Data Vault Q21 | `clickhouse-server` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | `join_algorithm=grace_hash`, `grace_hash_join_initial_buckets=8` | vendor default |
| All other ClickHouse deployments / variants | all | vendor default | vendor default | vendor default |

## Data Vault Q5 join-order sweep (fresh sweep client)

Single executions via `scripts/tuning_evidence/capture.py:sweep()` using a fresh `clickhouse-driver` client against the notuning database after the timed rounds (passing only `database` plus inline `SETTINGS`, without BenchBox adapter session settings such as `max_threads=8`), ClickHouse 26.8.46.6:

| `query_plan_optimize_join_order_limit` | Seconds | Peak memory |
|---|---|---|
| unset (server default, value not recorded) | 88.5 | 2.00 GiB |
| 0 | 5.3 | 2.36 GiB |
| 16 | 0.5 | 0.26 GiB |

The query joins 14 tables. `EXPLAIN PLAN actions = 1` at limits 10 and 0 is in
`datavault-q5-plans/`.

## UAT cells at the gate limits

`make uat-cell ... SCALE=1 TIMEOUT_S=1200` with the harness join table empty.
measurement.yml cell `clickhouse-uat-cells`, run 48820880087, commit
215d786ca3462d59ca1be9a3bebb8ff11fd5b731. Server: ClickHouse 26.8.46.6 under
12g, 0 OOM kills. Same runner shape as above.

| Platform | Benchmark | Status | Wall time |
|---|---|---|---|
| clickhouse-server | datavault | passed | 468.6 s |
| clickhouse-server | tpch | passed | 25.5 s |
| clickhouse-server | tpchavoc | passed | 464.5 s |
| clickhouse-local | tpchavoc | passed | 283.2 s |
| clickhouse-local | tpch | passed | 31.3 s |

In this run, Data Vault SF1 on clickhouse-server finished within the 1200 s cell
limit, so no runtime-envelope prune was needed for these five cells. Scheduled
trunk UAT is the release evidence.

## Files

- `datavault-sf1-26.8-defaults-gha-summary.md`: harness summary for Data Vault Q5 and Q21.
- `datavault-q5-26.8-defaults-gha-capture.md`, `datavault-q21-26.8-defaults-gha-capture.md`: per-arm memory and the setting sweep.
- `tpch-q21-26.8-defaults-12g-gha-capture.md`: TPC-H Q21 at 12g.
- `datavault-q5-25.8-vs-26.8-gha.md` and `datavault-q5-25.8-vs-26.8-gha-comparison.json`: matched Q5 comparison of 25.8.33.6 and 26.8.46.6 at vendor defaults.
- `datavault-q5-25.8-26.8-26.10-gha.md` and `datavault-q5-25.8-26.8-26.10-gha-comparison.json`: matched Q5 comparison of 25.8.33.6, 26.8.46.6 and 26.10.30.10 at vendor defaults.
- `../datavault-q5-plans/q5-explain-plan-join-order-limit-10.txt` and `...-limit-0.txt`.
