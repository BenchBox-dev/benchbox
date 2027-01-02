# Data Vault SF1 Q5 on ClickHouse 25.8 and 26.8 at vendor defaults

measurement.yml cell `clickhouse-q5-versions`, run 49794950218, commit
542023334d32f39604144b08721b003a1c9d0a1f (clean tree, dispatched from
`develop`). GitHub-hosted ubuntu-latest, 4 vCPU, 16 GB RAM, x86_64. Each server
ran in a 12g container from its pinned image. Seed 42, one warm-up and nine
timed rounds per arm, untuned sessions with `max_threads` unset,
`max_memory_usage` 8 GiB and `max_execution_time` 300 s. The comparison verdict
passed with no problems (`datavault-q5-25.8-vs-26.8-gha-comparison.json`).

| Version | Image | Join-order limit | Load (s) | Q5 median (s) | Q5 min-max (s) | Rows | Timed peak (GiB) | Plan joins |
|---|---|---|---|---|---|---|---|---|
| 25.8.33.6 | `ghcr.io/benchbox-dev/clickhouse@sha256:0152dd511befe6a2c2ef53e930726179669b08116da78500b37c51c96ff5ee77` | setting absent | 42.2 | 5.95 | 5.59-6.03 | 5 | 2.71 | ConcurrentHashJoin, HashJoin |
| 26.8.46.6 | `ghcr.io/benchbox-dev/clickhouse@sha256:e49863ded96abdc0545bcd0320c1b99c979c18f27915eb6519a5546760d24cb9` | 10 (server default, read back) | 37.5 | 86.51 | 85.27-90.81 | 5 | 1.99 | SpillingHashJoin |

Both runs loaded the same data (manifest SHA-256
`f40563d01f62a278c73b1f9c27048d0bb52309d0fd72295f9449dbd6b3b18b82`) and
returned the same result (checksum `74d8a2a67f35a4c3348054617589bd9d`). On this
runner, the Q5 median at defaults is about 14.5 times longer on 26.8.46.6 than
on 25.8.33.6.

## Join-order sweep on 26.8.46.6

Single executions from the fresh sweep client against the notuning database,
after the timed rounds:

| `query_plan_optimize_join_order_limit` | Seconds | Peak memory (GiB) | Rows |
|---|---|---|---|
| unset (server default 10) | 89.8 | 1.99 | 5 |
| 0 | 6.0 | 2.35 | 5 |
| 16 | 0.6 | 0.26 | 5 |

25.8.33.6 has no `query_plan_optimize_join_order_limit` setting, so its sweep
and join-order plans were skipped. The 26.8.46.6 plans at limits 10, 0 and 16
are in the run's uploaded artifact.

## Scope

One runner shape and one query. ClickHouse reports a fix for this join-order
behaviour in 26.10 and later. A later run measures 26.10 together with these two
versions: `datavault-q5-25.8-26.8-26.10-gha.md`.
