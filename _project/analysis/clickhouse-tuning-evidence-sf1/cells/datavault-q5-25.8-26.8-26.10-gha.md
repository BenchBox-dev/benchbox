# Data Vault SF1 Q5 on ClickHouse 25.8, 26.8 and 26.10 at vendor defaults

measurement.yml cell `clickhouse-q5-versions`, run 53246807474, commit
14648fda80837faf30a3634b6880428505421bfa (clean tree, dispatched from
`develop`). GitHub-hosted ubuntu-latest, 4 vCPU (AMD EPYC 7763), 16 GB RAM,
x86_64. All three servers ran on the same host, one after the other, each in a
12g container from its pinned image. Seed 42, one warm-up and nine timed rounds
per arm, untuned sessions with `max_threads` unset, `max_memory_usage` 8 GiB and
`max_execution_time` 300 s. The comparison verdict passed with no problems
(`datavault-q5-25.8-26.8-26.10-gha-comparison.json`).

| Version | Image | Join-order limit | Load (s) | Q5 median (s) | Q5 min-max (s) | Rows | Timed peak (GiB) | Plan joins |
|---|---|---|---|---|---|---|---|---|
| 25.8.33.6 | `ghcr.io/benchbox-dev/clickhouse@sha256:0152dd511befe6a2c2ef53e930726179669b08116da78500b37c51c96ff5ee77` | setting absent | 41.3 | 5.51 | 5.15-5.77 | 5 | 2.72 | ConcurrentHashJoin, HashJoin |
| 26.8.46.6 | `ghcr.io/benchbox-dev/clickhouse@sha256:e49863ded96abdc0545bcd0320c1b99c979c18f27915eb6519a5546760d24cb9` | 10 (server default, read back) | 34.5 | 74.13 | 73.36-83.44 | 5 | 1.99 | SpillingHashJoin |
| 26.10.30.10 | `ghcr.io/benchbox-dev/clickhouse@sha256:0423b6d76626fe2868e8bfbeda848131464d65507978264fbed2bebca3649005` | 10 (server default, read back) | 40.5 | 0.82 | 0.81-0.85 | 5 | 0.10 | SpillingHashJoin |

All runs loaded the same data (manifest SHA-256
`8fe39a3ecec892683416de5005c702203ca9ff937e6f6d2f35acec66faa572ad`) and
returned the same result (checksum `v2:md5:1fbd0d452753bfa2bd65c3c2996fac7a`).
At defaults, the Q5 median on 26.10.30.10 is about 91 times shorter than on
26.8.46.6 and about 6.7 times shorter than on 25.8.33.6.

## Join-order sweep

Single executions from the fresh sweep client against the notuning database,
after the timed rounds:

| `query_plan_optimize_join_order_limit` | 26.8.46.6 (s) | 26.8.46.6 peak (GiB) | 26.10.30.10 (s) | 26.10.30.10 peak (GiB) |
|---|---|---|---|---|
| unset (server default 10) | 73.9 | 1.98 | 0.8 | 0.10 |
| 0 | 5.1 | 2.36 | 5.2 | 2.36 |
| 16 | 0.6 | 0.26 | 1.1 | 0.26 |

With join reordering off (limit 0), both versions take about the same time. The
gain on 26.10.30.10 therefore comes from the join order it chooses at the
default limit. 25.8.33.6 has no such setting, so its sweep and join-order plans
were skipped. The plans of the other two versions at limits 10, 0 and 16 are in
the run's uploaded artifact.

## Scope

One runner shape and one query. Compare times only within this run: the earlier
run 49794950218 used another host and another data manifest. ClickHouse
describes the cause and the fix in
<https://github.com/ClickHouse/ClickHouse/issues/140281>. BenchBox still pins
26.8 for its own runs.
