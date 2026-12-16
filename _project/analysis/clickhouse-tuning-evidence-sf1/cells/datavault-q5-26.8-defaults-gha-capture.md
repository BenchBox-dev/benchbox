# Capture for Data Vault Q5 on ClickHouse 26.8.46.6

Commit 7ec4963a62f2943321e7735898d3c088f4bfa415; harness output `/home/runner/work/_temp/measurement/clickhouse-defaults/datavault/harness.json`.

## Harness arms

| Arm | Passed | Failed | Peak memory (GiB) | Join setting | Plan join algorithms | Error |
|---|---|---|---|---|---|---|
| N | 8 | 0 | 2.06 | None | SpillingHashJoin |  |
| N2 | 8 | 0 | 2.06 | None | SpillingHashJoin |  |

## Setting sweep (fresh client against notuning database)

| Candidate | Settings | Result | Rows | Peak memory (GiB) | Seconds | Error |
|---|---|---|---|---|---|---|
| default | {} | pass | 5 | 2.00 | 88.5 |  |
| join_order_0 | {"query_plan_optimize_join_order_limit": 0} | pass | 5 | 2.36 | 5.3 |  |
| join_order_16 | {"query_plan_optimize_join_order_limit": 16} | pass | 5 | 0.26 | 0.5 |  |
