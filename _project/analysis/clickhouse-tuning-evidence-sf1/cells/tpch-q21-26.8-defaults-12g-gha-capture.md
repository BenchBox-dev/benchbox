# Capture for TPC-H Q21 on ClickHouse 26.8.46.6

Commit 7ec4963a62f2943321e7735898d3c088f4bfa415; harness output `/home/runner/work/_temp/measurement/clickhouse-defaults/tpch/harness.json`.

## Harness arms

| Arm | Passed | Failed | Peak memory (GiB) | Join setting | Plan join algorithms | Error |
|---|---|---|---|---|---|---|
| N2 | 8 | 0 | 0.07 | None | SpillingHashJoin |  |
| N | 8 | 0 | 0.07 | None | SpillingHashJoin |  |

## Setting sweep (fresh client against notuning database)

| Candidate | Settings | Result | Rows | Peak memory (GiB) | Seconds | Error |
|---|---|---|---|---|---|---|
| default | {} | pass | 100 | 0.07 | 0.3 |  |
