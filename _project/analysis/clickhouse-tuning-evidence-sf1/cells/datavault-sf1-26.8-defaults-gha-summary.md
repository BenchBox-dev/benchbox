# Tuning evidence: clickhouse-server datavault SF1.0

- Status: completed
- Started 2026-12-11T15:03:39.564752+00:00, finished 2026-12-11T15:29:18.303536+00:00
- Harness version 1, commit 7ec4963a62f2943321e7735898d3c088f4bfa415
- Host: runnervm5g69j, Linux-7.0.0-1020-azure-x86_64-with-glibc2.43, 4 CPUs, 15.6 GB
- Cache policy: warm (cold-cache support: partial: drops the mark, uncompressed and query caches; the guest page cache is kept)
- Rounds: 7 requested, 7 accepted, warm-up 1, seed 42, 2000 bootstrap resamples, 95% CI
- Per-query timeout 300.0s, host load ceiling 12.0 with 5 retries, throughput streams off
- Data: /home/runner/work/_temp/data/datavault_sf1; benchmark queries in the adapter's dialect, default substitution parameters
- Rule thresholds: min_rounds 7, aa_point_low 0.95, aa_point_high 1.05, load_settle_ratio 1.5, slow_query_ratio 1.5

## Arms

| Arm | Load | Session | Template | Engine | Load s | Settle s | Settled | Load+settle s | Notes |
|---|---|---|---|---|---|---|---|---|---|
| N | notuning | notuning | notuning | 26.8.46.6 | 33.1 | 2.0 (clickhouse_merge_settle) | yes | 35.2 | - |
| N2 | notuning | notuning | notuning | 26.8.46.6 | 30.9 | 2.0 (clickhouse_merge_settle) | yes | 33.0 | - |

## Container memory evidence

- Container ch via docker Docker version 29.4.2, build 055a478; runtime -
- Guest memory.max: 12884901888
- OOM kills during the run: 0

## Calibration

- Source: in-run arm N2; passed: yes; G 0.9874 [0.9183, 1.0128]
- Noise: |G-1| 0.0126; per-query |ratio-1| median 0.015, max 0.027 (Q21); median per-query CI half-width 0.054

## N2 vs N

- G over 2 queries passing in both arms: 0.9874 [0.9183, 1.0128]
- G with each failed query at 300.0s: 0.9874
- Failures: N none; N2 none
- Sum of medians (common set): N 88.987s, N2 89.152s
- Total elapsed over accepted rounds: N 619.767s, N2 619.040s
- Answer mismatches: none

| Q | N median ms | N2 median ms | Ratio | 95% CI | Rows read ratio | Peak memory ratio |
|---|---|---|---|---|---|---|
| 5 | 87995.2 | 88187.9 | 1.002 | [0.946, 1.048] | 1.00 | 1.00 |
| 21 | 991.5 | 964.5 | 0.973 | [0.881, 0.996] | 1.00 | 1.01 |

## Correctness

- Reference arm N; mismatching executions: 0

## Host load per round

| Phase | Round | Attempt | Load before | Load after | Accepted | Reason |
|---|---|---|---|---|---|---|
| warmup | 0 | 0 | - | - | yes |  |
| timed | 0 | 0 | 8.28 | 8.58 | yes |  |
| timed | 1 | 0 | 8.58 | 8.53 | yes |  |
| timed | 2 | 0 | 8.53 | 8.92 | yes |  |
| timed | 3 | 0 | 8.92 | 8.72 | yes |  |
| timed | 4 | 0 | 8.72 | 8.83 | yes |  |
| timed | 5 | 0 | 8.83 | 8.83 | yes |  |
| timed | 6 | 0 | 8.83 | 8.59 | yes |  |
