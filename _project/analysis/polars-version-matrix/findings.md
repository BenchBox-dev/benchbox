# Polars version matrix: findings

Method, controls and selection rules: `methodology.md`. Qualification evidence: `qualification.json`. The analyzer output for each of the three matrix runs is in its own directory: `ssb-clickbench/`, `tpch/` and `tpcds/`, each with `polars-version-matrix-analysis.json` (cells, outcomes, reasons and comparisons) and `polars-version-matrix-comparisons.csv`. `2026-12-04/` is the public replay of the SSB and ClickBench run: measurement projections, a verifier and the digests of the analyzer outputs in `ssb-clickbench/`. The completed runs are staged for the corpus and are being published in separate changes; they are not yet published. See "Publication" in `methodology.md`.

Totals are the sum of per-query wall times of the final measured iteration of one power run, in seconds: median (min-max) of three rounds. Cell medians, ranges, outcomes and every analyzer comparison are read from the analyzer output. Per-run details that the analyzer output does not carry (exit codes, peak footprint, per-round swap growth, load averages and the round effect) are read from the run manifests; only the SSB and ClickBench manifest is committed, as a projection in `2026-12-04/`. Every such value is labelled "manifest" where it appears. Values marked "computed" are derived from the cell medians and ranges with the same candidate-mover rule; they are not among the analyzer's 48 comparisons.

Setups A, B and C use `--execution-engine default`, `--execution-engine in-memory`, and `--execution-engine streaming`, respectively.

These runs replace the 2026-11-20 run as the analysis of record; the earlier outputs are removed from the tree and kept as history in "Earlier runs".

## Summary

- On the default engine, Polars 2.x is about twice as fast as 1.44.2 on SSB and ClickBench: 2.0.0 is -48.5% on SSB and -47.7% on ClickBench, 2.1.0 is -51.3% and -51.7%. All four are candidate movers.
- On TPC-H and TPC-DS there is no default-engine comparison with 1.x. Every 1.x default-engine TPC-H run passed a resource limit in at least one round: 1.31.0, 1.35.2 and 1.40.1 were stopped at the 11 GiB memory limit in every round, and 1.44.2 exceeded the 1 GiB swap limit in one round (manifest; the analyzer output records only `resource-policy-exceeded`). On the default engine, 2.0.0 ran TPC-H in 6.61 s and 2.1.0 in 5.81 s.
- Most of the default-engine gain comes from the streaming engine, and most of that was already available on 1.44.2. 1.44.2 streaming (C) against 1.44.2 default (A) is SSB -41.9% and ClickBench -42.8% (computed; non-overlapping ranges), which is 86% and 90% of 2.0.0's default-engine gain and 82% and 83% of 2.1.0's.
- Streaming against streaming (setup C), 2.x is faster than 1.44.2 on TPC-H, SSB and ClickBench: -12.3% to -12.6% for 2.0.0 and -14.9% to -25.7% for 2.1.0. Five of the six are candidate movers; 2.0.0 on TPC-H is not, because its range overlaps 1.44.2's.
- Forced to the in-memory engine (setup B), 2.x is not faster than 1.44.2's default: -0.0% to +19.5% where both qualified, and none is a candidate mover.
- 2.1.0 against 2.0.0 (computed): on TPC-H 2.1.0 is faster on the default engine (-12.2%) and on streaming (-15.0%), and both are candidate movers. On SSB and ClickBench the medians differ by -3.0% to -10.1%, and none is a candidate mover.
- TPC-DS at scale factor 10 is decided by memory on this 16 GiB host. Only 2.0.0 on the default engine qualified (39.35 s). Every other TPC-DS cell had at least one round stopped at the memory limit, stopped by the heavy-work watchdog from outside the runner, or crashed, except 2.0.0 and 1.44.2 streaming: their runs peaked at 6.9-7.8 GiB and were set aside because host swap growth passed the 1 GiB limit or the host safety monitor stopped them (manifest; the analyzer output records only the outcome), so TPC-DS has no version comparison.

## Headline comparisons

### 2.0.0 default engine (A) against 1.44.2 default engine (A)

| Benchmark | Candidate | Baseline | Median change | Ranges overlap | Candidate mover |
|---|---|---|---|---|---|
| tpch | 2.0.0 A: 6.61 (6.47-6.65) | 1.44.2 A: not reported | no comparison: 1.44.2 A not reported | | |
| tpcds | 2.0.0 A: 39.35 (38.21-41.09) | 1.44.2 A: not reported | no comparison: 1.44.2 A not reported | | |
| ssb | 2.0.0 A: 3.81 (3.57-4.38) | 1.44.2 A: 7.40 (6.96-9.23) | -48.5% (1.94x) | no | yes |
| clickbench | 2.0.0 A: 2.37 (2.28-2.37) | 1.44.2 A: 4.53 (4.43-4.83) | -47.7% (1.91x) | no | yes |

### 2.1.0 default engine (A) against 1.44.2 default engine (A)

| Benchmark | Candidate | Baseline | Median change | Ranges overlap | Candidate mover |
|---|---|---|---|---|---|
| tpch | 2.1.0 A: 5.81 (5.72-5.90) | 1.44.2 A: not reported | no comparison: 1.44.2 A not reported | | |
| tpcds | 2.1.0 A: not reported | 1.44.2 A: not reported | no comparison: 2.1.0 A not reported; 1.44.2 A not reported | | |
| ssb | 2.1.0 A: 3.60 (3.59-3.80) | 1.44.2 A: 7.40 (6.96-9.23) | -51.3% (2.05x) | no | yes |
| clickbench | 2.1.0 A: 2.19 (2.11-2.28) | 1.44.2 A: 4.53 (4.43-4.83) | -51.7% (2.07x) | no | yes |

### In-memory (B) against 1.44.2 default engine (A)

| Benchmark | Candidate | Baseline | Median change | Ranges overlap | Candidate mover |
|---|---|---|---|---|---|
| tpch | 2.0.0 B: not reported | 1.44.2 A: not reported | no comparison: 2.0.0 B not reported; 1.44.2 A not reported | | |
| tpch | 2.1.0 B: 11.47 (11.39-12.47) | 1.44.2 A: not reported | no comparison: 1.44.2 A not reported | | |
| tpcds | 2.0.0 B: not reported | 1.44.2 A: not reported | no comparison: 2.0.0 B not reported; 1.44.2 A not reported | | |
| tpcds | 2.1.0 B: not reported | 1.44.2 A: not reported | no comparison: 2.1.0 B not reported; 1.44.2 A not reported | | |
| ssb | 2.0.0 B: not reported | 1.44.2 A: 7.40 (6.96-9.23) | no comparison: 2.0.0 B not reported | | |
| ssb | 2.1.0 B: 8.84 (7.44-9.15) | 1.44.2 A: 7.40 (6.96-9.23) | +19.5% (0.84x) | yes | no |
| clickbench | 2.0.0 B: 5.04 (4.56-6.58) | 1.44.2 A: 4.53 (4.43-4.83) | +11.2% (0.90x) | yes | no |
| clickbench | 2.1.0 B: 4.53 (4.40-5.07) | 1.44.2 A: 4.53 (4.43-4.83) | -0.0% (1.00x) | yes | no |

### Streaming (C) against 1.44.2 streaming (C)

| Benchmark | Candidate | Baseline | Median change | Ranges overlap | Candidate mover |
|---|---|---|---|---|---|
| tpch | 2.0.0 C: 6.98 (6.76-8.44) | 1.44.2 C: 7.99 (7.96-8.11) | -12.6% (1.14x) | yes | no |
| tpch | 2.1.0 C: 5.93 (5.85-5.96) | 1.44.2 C: 7.99 (7.96-8.11) | -25.7% (1.35x) | no | yes |
| tpcds | 2.0.0 C: not reported | 1.44.2 C: not reported | no comparison: 2.0.0 C not reported; 1.44.2 C not reported | | |
| tpcds | 2.1.0 C: not reported | 1.44.2 C: not reported | no comparison: 2.1.0 C not reported; 1.44.2 C not reported | | |
| ssb | 2.0.0 C: 3.77 (3.44-3.84) | 1.44.2 C: 4.30 (4.23-4.37) | -12.3% (1.14x) | no | yes |
| ssb | 2.1.0 C: 3.66 (3.59-3.83) | 1.44.2 C: 4.30 (4.23-4.37) | -14.9% (1.18x) | no | yes |
| clickbench | 2.0.0 C: 2.27 (2.25-2.44) | 1.44.2 C: 2.59 (2.52-2.60) | -12.3% (1.14x) | no | yes |
| clickbench | 2.1.0 C: 2.15 (2.13-2.22) | 1.44.2 C: 2.59 (2.52-2.60) | -17.2% (1.21x) | no | yes |

### 2.1.0 against 2.0.0 (computed)

| Benchmark | Candidate | Baseline | Median change | Ranges overlap | Candidate mover |
|---|---|---|---|---|---|
| tpch | 2.1.0 A: 5.81 (5.72-5.90) | 2.0.0 A: 6.61 (6.47-6.65) | -12.2% (1.14x) | no | yes |
| tpch | 2.1.0 B: 11.47 (11.39-12.47) | 2.0.0 B: not reported | no comparison: 2.0.0 B not reported | | |
| tpch | 2.1.0 C: 5.93 (5.85-5.96) | 2.0.0 C: 6.98 (6.76-8.44) | -15.0% (1.18x) | no | yes |
| tpcds | 2.1.0 A: not reported | 2.0.0 A: 39.35 (38.21-41.09) | no comparison: 2.1.0 A not reported | | |
| tpcds | 2.1.0 B: not reported | 2.0.0 B: not reported | no comparison: 2.1.0 B not reported; 2.0.0 B not reported | | |
| tpcds | 2.1.0 C: not reported | 2.0.0 C: not reported | no comparison: 2.1.0 C not reported; 2.0.0 C not reported | | |
| ssb | 2.1.0 A: 3.60 (3.59-3.80) | 2.0.0 A: 3.81 (3.57-4.38) | -5.3% (1.06x) | yes | no |
| ssb | 2.1.0 B: 8.84 (7.44-9.15) | 2.0.0 B: not reported | no comparison: 2.0.0 B not reported | | |
| ssb | 2.1.0 C: 3.66 (3.59-3.83) | 2.0.0 C: 3.77 (3.44-3.84) | -3.0% (1.03x) | yes | no |
| clickbench | 2.1.0 A: 2.19 (2.11-2.28) | 2.0.0 A: 2.37 (2.28-2.37) | -7.7% (1.08x) | no | no |
| clickbench | 2.1.0 B: 4.53 (4.40-5.07) | 2.0.0 B: 5.04 (4.56-6.58) | -10.1% (1.11x) | yes | no |
| clickbench | 2.1.0 C: 2.15 (2.13-2.22) | 2.0.0 C: 2.27 (2.25-2.44) | -5.6% (1.06x) | no | no |

### 1.44.2 streaming (C) against 1.44.2 default (A) (computed)

| Benchmark | Candidate | Baseline | Median change | Ranges overlap | Candidate mover |
|---|---|---|---|---|---|
| tpch | 1.44.2 C: 7.99 (7.96-8.11) | 1.44.2 A: not reported | no comparison: 1.44.2 A not reported | | |
| tpcds | 1.44.2 C: not reported | 1.44.2 A: not reported | no comparison: 1.44.2 C not reported; 1.44.2 A not reported | | |
| ssb | 1.44.2 C: 4.30 (4.23-4.37) | 1.44.2 A: 7.40 (6.96-9.23) | -41.9% (1.72x) | no | yes |
| clickbench | 1.44.2 C: 2.59 (2.52-2.60) | 1.44.2 A: 4.53 (4.43-4.83) | -42.8% (1.75x) | no | yes |

The share of the default-engine gain that 1.44.2 already had on streaming is the 1.44.2 A to C saving divided by the 1.44.2 A to 2.x A saving, from the medians: SSB 86% of 2.0.0's and 82% of 2.1.0's, ClickBench 90% and 83%.

## Trend by version

### Setup A

| Benchmark | 1.31.0 | 1.35.2 | 1.40.1 | 1.44.2 | 2.0.0 | 2.1.0 |
|---|---|---|---|---|---|---|
| tpch | not reported | not reported | not reported | not reported | 6.61 (6.47-6.65) | 5.81 (5.72-5.90) |
| tpcds | not reported | not reported | not reported | not reported | 39.35 (38.21-41.09) | not reported |
| ssb | 8.28 (7.58-8.52) | not reported | 8.09 (7.98-10.05) | 7.40 (6.96-9.23) | 3.81 (3.57-4.38) | 3.60 (3.59-3.80) |
| clickbench | 5.37 (4.74-5.58) | 4.97 (4.67-5.22) | 4.67 (4.52-5.33) | 4.53 (4.43-4.83) | 2.37 (2.28-2.37) | 2.19 (2.11-2.28) |

### Setup C

| Benchmark | 1.31.0 | 1.40.1 | 1.44.2 | 2.0.0 | 2.1.0 |
|---|---|---|---|---|---|
| tpch | 11.45 (11.25-11.54) | 8.18 (7.67-8.28) | 7.99 (7.96-8.11) | 6.98 (6.76-8.44) | 5.93 (5.85-5.96) |
| tpcds | not reported | not reported | not reported | not reported | not reported |
| ssb | 4.53 (4.52-4.70) | 4.35 (4.25-4.60) | 4.30 (4.23-4.37) | 3.77 (3.44-3.84) | 3.66 (3.59-3.83) |
| clickbench | 3.30 (3.02-3.32) | 2.65 (2.59-2.79) | 2.59 (2.52-2.60) | 2.27 (2.25-2.44) | 2.15 (2.13-2.22) |

### Setup B

| Benchmark | 2.0.0 | 2.1.0 |
|---|---|---|
| tpch | not reported | 11.47 (11.39-12.47) |
| tpcds | not reported | not reported |
| ssb | not reported | 8.84 (7.44-9.15) |
| clickbench | 5.04 (4.56-6.58) | 4.53 (4.40-5.07) |

## Cells that did not qualify

Outcomes, peak resident set size and swap growth are the analyzer's. Exit codes are from the manifests and are not in the committed output: -9 is the runner's own stop, at the 11 GiB memory limit or by its host safety monitor; 143 is a SIGTERM whose origin was not recorded, and 138 and 139 are crashes. A `resource-policy-exceeded` run with exit -9 was stopped by the runner; one without was finished and ruled out afterwards by the 1 GiB swap limit. Peak footprint, which is what the 11 GiB limit applies to, is not in the output; the one value quoted from the manifests is in "Earlier runs". `stopped-outside-runner` is a run stopped twice from outside the runner; each of the four matches a `watchdog_kill` record (exit 143) in the heavy-work run log (`~/.benchbox/heavy-runs.jsonl`); see `methodology.md`.

| Benchmark | Setup | Version | Outcomes by round | Largest peak RSS (GiB) | Largest swap growth (GiB) |
|---|---|---|---|---|---|
| tpch | A | 1.31.0 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 5.21 | 3.48 |
| tpch | A | 1.35.2 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 5.03 | 0.74 |
| tpch | A | 1.40.1 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 4.65 | 1.10 |
| tpch | A | 1.44.2 | resource-policy-exceeded, completed, completed | 5.29 | 1.13 |
| tpch | B | 2.0.0 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 5.48 | 0.14 |
| tpcds | A | 1.31.0 | resource-policy-exceeded, stopped-outside-runner, resource-policy-exceeded | 2.03 | 2.14 |
| tpcds | A | 1.35.2 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 6.07 | 5.66 |
| tpcds | A | 1.40.1 | resource-policy-exceeded, resource-policy-exceeded, stopped-outside-runner | 5.38 | 0.34 |
| tpcds | A | 1.44.2 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 5.41 | 5.29 |
| tpcds | A | 2.1.0 | stopped-outside-runner, resource-policy-exceeded, resource-policy-exceeded | 4.23 | 1.97 |
| tpcds | B | 2.0.0 | resource-policy-exceeded, stopped-outside-runner, resource-policy-exceeded | 6.06 | 0.80 |
| tpcds | B | 2.1.0 | resource-policy-exceeded, execution-failure, resource-policy-exceeded | 6.10 | 7.47 |
| tpcds | C | 1.31.0 | execution-failure, execution-failure, execution-failure | 4.24 | 1.73 |
| tpcds | C | 1.40.1 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 5.58 | 4.61 |
| tpcds | C | 1.44.2 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 5.42 | 6.89 |
| tpcds | C | 2.0.0 | resource-policy-exceeded, resource-policy-exceeded, completed | 4.74 | 7.13 |
| tpcds | C | 2.1.0 | resource-policy-exceeded, resource-policy-exceeded, resource-policy-exceeded | 3.50 | 4.26 |
| ssb | A | 1.35.2 | completed, resource-policy-exceeded, completed | 4.91 | 1.06 |
| ssb | B | 2.0.0 | completed, completed, resource-policy-exceeded | 4.81 | 1.24 |

## Candidate movers

48 comparisons were made; 25 are candidate movers (median change of at least 10% with non-overlapping min-max ranges). These are cell totals, not individual queries.

| Benchmark | Candidate | Baseline frame | Baseline | Median change |
|---|---|---|---|---|
| clickbench | 1.40.1 C | oldest | 1.31.0 C | -19.7% |
| clickbench | 1.44.2 C | oldest | 1.31.0 C | -21.4% |
| clickbench | 2.0.0 A | oldest | 1.31.0 A | -55.9% |
| clickbench | 2.0.0 C | oldest | 1.31.0 C | -31.0% |
| clickbench | 2.1.0 A | oldest | 1.31.0 A | -59.3% |
| clickbench | 2.1.0 C | oldest | 1.31.0 C | -34.9% |
| clickbench | 1.31.0 C | reference | 1.44.2 C | +27.1% |
| clickbench | 2.0.0 A | reference | 1.44.2 A | -47.7% |
| clickbench | 2.0.0 C | reference | 1.44.2 C | -12.3% |
| clickbench | 2.1.0 A | reference | 1.44.2 A | -51.7% |
| clickbench | 2.1.0 C | reference | 1.44.2 C | -17.2% |
| ssb | 2.0.0 A | oldest | 1.31.0 A | -54.0% |
| ssb | 2.0.0 C | oldest | 1.31.0 C | -16.7% |
| ssb | 2.1.0 A | oldest | 1.31.0 A | -56.4% |
| ssb | 2.1.0 C | oldest | 1.31.0 C | -19.1% |
| ssb | 2.0.0 A | reference | 1.44.2 A | -48.5% |
| ssb | 2.0.0 C | reference | 1.44.2 C | -12.3% |
| ssb | 2.1.0 A | reference | 1.44.2 A | -51.3% |
| ssb | 2.1.0 C | reference | 1.44.2 C | -14.9% |
| tpch | 1.40.1 C | oldest | 1.31.0 C | -28.5% |
| tpch | 1.44.2 C | oldest | 1.31.0 C | -30.2% |
| tpch | 2.0.0 C | oldest | 1.31.0 C | -39.0% |
| tpch | 2.1.0 C | oldest | 1.31.0 C | -48.2% |
| tpch | 1.31.0 C | reference | 1.44.2 C | +43.3% |
| tpch | 2.1.0 C | reference | 1.44.2 C | -25.7% |

## Earlier runs

The table and the 2026-11-20 values below are history. Their analyzer outputs (`polars-version-matrix-analysis.json` and `-comparisons.csv` in this directory) were removed when this analysis replaced them; they remain in the repository history at commit `326c3e7fbd` and earlier. The 2026-10-09 and 2026-11-19 values were recorded in the earlier findings.

The default-engine headline, 2.0.0 against 1.44.2, in each run of this matrix:

| Run | BenchBox commit | Host | TPC-H | SSB | ClickBench |
|---|---|---|---|---|---|
| 2026-10-09 | `ecd08a9f0` | other work active | -42.3% | -38.3% | -49.8% |
| 2026-11-19 | `82e76af81` | other work active | -41.7% | -36.2% | -49.6% |
| 2026-11-20 | `82e76af81` | no other BenchBox work at the start | -45.3% | -36.8% | -51.4% |
| 2026-12-04 to 2026-12-06 | `864f95afb3`, `25b23fd120` | other heavy work paused | no comparison | -48.5% | -47.7% |

The earlier runs measured one iteration per invocation and limited memory by resident set size, which leaves out compressed and swapped pages. These runs measure three iterations per invocation, time the last, and limit memory by the process tree's physical footprint, which includes compressed pages. The stricter limit is the main reason no 1.x default-engine TPC-H cell qualified: 1.31.0, 1.35.2 and 1.40.1 peaked at 5.7 to 7.7 GiB of resident set size in the 2026-11-20 run, and passed the 11 GiB footprint limit here in every round (11.8 to 13.4 GiB at the stop, from the manifests). The 1.44.2 default-engine SSB median also moved, from 5.18 s in the 2026-11-20 analyzer output to 7.40 s, with a wide range (6.96 to 9.23 s); it is the least stable baseline in this run, and it accounts for most of the change in the SSB headline.

## Limits and what was not shown

- Correctness evidence. Value-level agreement was checked per version and setup with the cross-surface gates before the 2026-11-20 run and was not rerun after the later query changes listed in `methodology.md`, at scale factor 0.01 for TPC-H and TPC-DS and 0.1 for SSB and ClickBench. At the measured scale factor 10 only per-query row counts against DuckDB SQL results were checked, on the iteration run with the reference's query stream, so no claim of value-level correctness at scale factor 10 is made. ClickBench query 43 is paginated (`LIMIT 10 OFFSET 1000`), and its reference row count is derived from the unpaginated count: 0 rows at scale factor 10. TPC-DS query 41 returned the reference's 12 rows in every completed run; earlier runs returned 10. It is still left out of the TPC-DS common-query totals.
- Engine. The recorded engine is the requested collect policy. Streaming fallback and intermediate materialization were not observed.
- Not comparable with DuckDB. Polars timings include reading Parquet in each run; DuckDB matrix timings read a pre-loaded database. No speed comparison with DuckDB is made.
- Candidate movers are cell totals, flagged when the median changes by at least 10% and the min-max ranges do not overlap. They are candidates, not significant results. Three rounds per cell do not support a significance test, and 48 analyzer comparisons plus 9 computed ones were made. No per-query movers are reported.
- Resource outcomes depend on this host (Apple M4, 10 cores, 16 GiB) and on the limits in `methodology.md`. Swap growth is measured for the whole host, not per process, so other work on the host counts against a run.
- TPC-DS. Of 39 TPC-DS runs, 4 completed, 27 passed a resource limit, 4 failed (1.31.0 streaming crashed in all three rounds, exit 138 or 139, as in every earlier run; one 2.1.0 in-memory run ended on a SIGTERM of unrecorded origin, exit 143 (manifest)), and 4 were stopped twice from outside the runner by the heavy-work watchdog (a `watchdog_kill` record, exit 143, for each) and recorded as `stopped-outside-runner`. Whether 1.x or 2.1.0 would complete TPC-DS at scale factor 10 on a host with more memory is not established.
- Round effect (computed from the manifests' per-run totals, not committed). Averaged over the 33 qualified cells, round 1 ran 1.4% below each cell median, round 2 3.7% above and round 3 0.6% above. Comparing each cell's fastest round instead of its median gives the default-engine headline against 1.44.2 as SSB -48.6% and -48.4% and ClickBench -48.5% and -52.3% for 2.0.0 and 2.1.0, the same direction and size.
- 1.35.2 is in setup A only; see `methodology.md`. Versions 1.0.0, 1.12.0 and 1.22.0 were excluded after the 2026-10-09 probe.
- Two commits. SSB, ClickBench and TPC-H ran at `864f95afb3`; TPC-DS ran at the later `25b23fd120`, which also records runs stopped from outside the runner. Every cell of one benchmark ran on one commit with one shuffle seed (20261128) and identical pins, so no comparison crosses the two commits.
