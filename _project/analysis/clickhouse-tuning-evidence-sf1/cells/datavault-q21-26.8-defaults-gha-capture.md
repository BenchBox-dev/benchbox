# Capture for Data Vault Q21 on ClickHouse 26.8.46.6

Commit 7ec4963a62f2943321e7735898d3c088f4bfa415; harness output `/home/runner/work/_temp/measurement/clickhouse-defaults/datavault/harness.json`.

## Harness arms

| Arm | Passed | Failed | Peak memory (GiB) | Join setting | Plan join algorithms | Error |
|---|---|---|---|---|---|---|
| N2 | 8 | 0 | 1.07 | None | SpillingHashJoin |  |
| N | 8 | 0 | 0.36 | None | SpillingHashJoin |  |

## Setting sweep (fresh client against notuning database)

| Candidate | Settings | Result | Rows | Peak memory (GiB) | Seconds | Error |
|---|---|---|---|---|---|---|
| default | {} | pass | 100 | 0.34 | 1.1 |  |
| join_order_0 | {"query_plan_optimize_join_order_limit": 0} | pass | 100 | 2.38 | 1.9 |  |
| join_order_16 | {"query_plan_optimize_join_order_limit": 16} | pass | 100 | 0.32 | 0.9 |  |
