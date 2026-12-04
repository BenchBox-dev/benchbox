# Performance Smoke

BenchBox runs a small perf-smoke job nightly
to catch orchestration-overhead regressions early. It's deliberately narrow: one platform
(DuckDB), one benchmark (TPC-H), one scale (SF=0.01), one phase (power).
The goal is to surface regressions in the result builder, dialect
translation, validation passes, and lazy-loading machinery - not to
benchmark DuckDB itself.

## How it works

1. CI runs `benchbox run --platform duckdb --benchmark tpch --scale 0.01 --phases power`.
2. CI reads the runner's CPU model from the result it just recorded
   (`environment.cpu_model`, lower-cased, whitespace collapsed) and picks the
   checked-in baseline for that model: `_project/baselines/perf_smoke_duckdb_tpch_001/<cpu-slug>.json`,
   where the slug is the model name with every run of non-alphanumerics replaced by `-`
   (for example `amd-epyc-7763-64-core-processor.json`).
3. With a baseline, CI calls `benchbox compare` against it with
   `--fail-on-regression 10% --min-regression-delta 5ms --min-aggregate-regression-delta 31ms`.
   Without one, the step writes a **neutral** verdict with the reason to the step summary
   (and a `::warning::` annotation naming the model), runs no comparison and exits 0. A model never falls back to
   another model's baseline or to a pooled one.
4. Result JSON (baselines + current) is uploaded as a 14-day artifact.

**Current state:** no per-model baseline is committed yet, so every night is
neutral until the first rebuild below. Baselines may only be built from nights on `develop` after
the DuckDB timer fix (#4591, merged 2026-12-02 00:37 UTC); earlier nights on the EPYC 7763 carry
the regression (#4212). If no baseline at all is committed by `FIRST_BASELINE_DEADLINE`
(2026-12-16, in `scripts/perf_smoke_baseline.py`), every night fails until one is, so the gate
cannot stay neutral unnoticed.

The gate runs in the nightly T3 perf domain of `.github/workflows/nightly-v2.yml`.
The pull-request job on the retired `release` branch no longer exists.

Detection limits of this gate, with measured examples, are recorded in
[nightly-perf-gate-review.md](nightly-perf-gate-review.md).

## Noise floor

At SF=0.01 every TPC-H query runs in 3 to 13 ms on a hosted runner, so a
percentage threshold alone flags scheduling jitter. A query counts as
regressed only when it is more than 10% slower **and** more than 5 ms
slower than the baseline. Totals and other aggregates count as regressed
only when they are more than 10% slower **and** more than 31 ms slower.

The initial per-query floor comes from the five `t3-perf-result` artifacts of nightly runs
43254687916, 43453477982, 43604460150, 43726725879 and 43916000915 (2026-11-12 to
2026-11-16), all recorded with `run.timing_method` 2. `benchbox compare`
judges each query by its last recorded execution, so the spread is measured
on that value: for each query, the difference between its highest and
lowest value across those runs. The largest spread was 2.7 ms (Q18). That is
below the 4 ms level at which a flat 5 ms floor stops being safe, so the
floor is the flat 5 ms. Recompute it from fresh artifacts whenever the baseline is refreshed.

The aggregate floor uses the same 1.25 rule on the totals of those five runs:
261.1 to 285.7 ms, a spread of 24.6 ms, so the floor is 1.25 times 24.6 rounded
up to a whole millisecond: 31 ms.

## Refreshing the baselines

Each CPU model has its own baseline, rebuilt from several CI runs, never
from one run. A single run carries its own noise, so copying it over a
baseline only moves the noise problem. A baseline file is the per-query
median of at least five retained `t3-perf-result` artifacts from scheduled
nightly runs on `develop` that ran on that CPU model. Next to it,
`<cpu-slug>.sources.json` records the source runs, their totals, the
`timing_method`, the `--since` cut-off and the model's own regression floor.

Hosted runners come from several CPU models, and a night's total time can
differ by up to 25% between them (in a first refresh: EPYC 9V74 about
440 ms, Xeon 520 to 535 ms, EPYC 7763 540 to 590 ms) while the threshold is
10%. A pooled or slowest-model baseline therefore lets the runner's CPU decide
the verdict, so each night is compared with the baseline of its own CPU model
only. A model with fewer than five results gets no baseline and its nights
are neutral: not failed, not compared, reported in the step summary. The
builder writes a baseline for every model that has five results and reports
the models it skipped.

Every source of one model must record the same `run.timing_method`; the
builder refuses results that mix methods or record none, and writes that
method into the baseline's `run` block. `benchbox compare` refuses to compare
results of different timing methods, so rebuild the baselines whenever the
timing method of the nightly result changes.

The floors in the workflow (5 ms per query, 31 ms aggregate) were measured
before the per-model split. The builder prints each model's per-query floor
and records it in its sources file; if a model's floor differs from the
workflow value, update `--min-regression-delta` in
`.github/workflows/nightly-v2.yml` (a test checks that every committed sources
file agrees with it). The aggregate floor is not computed by the builder: use
1.25 times the spread of the model's totals, rounded up.

Refresh after:

- An intentional perf-improving change has landed and you want to lock
  in the new floor.
- A runner change or a DuckDB upgrade that shifts every query broadly.

Procedure (first rebuild and every refresh):

```
# 1. Pick unexpired scheduled nightly runs on develop (artifacts are kept for
#    14 days) and download each artifact into its own empty directory. Runs
#    before the #4591 merge are excluded by --since in step 2, so listing
#    them is harmless.
gh run list --workflow nightly-v2.yml --event schedule --branch develop --limit 15
gh run download <run-id> -n t3-perf-result -D <empty-dir>/<run-id>

# 2. Build every model that has at least five results after the cut-off.
#    Pass each result as <run-id>=<path to the tpch_sf001_duckdb_sql_*.json file>.
uv run -- python scripts/perf_smoke_baseline.py \
  <run-id>=<path> <run-id>=<path> ... \
  --since 3a7da43a9d \
  --output-dir _project/baselines/perf_smoke_duckdb_tpch_001

# 3. Replay every source result against its own model's baseline with the gate
#    options. Each must pass unless it carries a real slowdown, which the pull
#    request names.
uv run -- benchbox compare _project/baselines/perf_smoke_duckdb_tpch_001/<cpu-slug>.json \
  <path> --fail-on-regression 10% --min-regression-delta <floor>ms \
  --min-aggregate-regression-delta <aggregate-floor>ms

# 4. Stage the files. _project/ is ignored, so first-time files need
#    `git add -f`; edits to tracked files do not. Open the pull request: it
#    replaces what the gate compares against.
```

`--since` takes an ISO timestamp or a commit (its committer date is used);
results at or before it are ignored. `--cpu-model` builds one model only. The
builder exits 2 when no model has five results after the cut-off, and a model
whose results mix timing methods or queries is refused. It prints each model's
largest per-query spread and floor.

A night is always compared with a baseline of its own CPU model, so a
failing aggregate with no single query explaining it is more likely noise or a
real slowdown than hardware; re-run once before treating it as a regression.

## Troubleshooting

- **Flake on GH runners**: re-run the nightly perf domain once. If it persists,
  open an issue so the baseline or threshold can be reviewed.
- **Neutral verdict every night**: the step summary names the runner's CPU
  model; rebuild with the procedure above once that model has five post-fix results.
- **Compare command errors**: validate the baseline with
  `uv run -- python -c 'import json,sys; json.load(open(sys.argv[1]))' _project/baselines/perf_smoke_duckdb_tpch_001/<cpu-slug>.json`.
- **Baseline drift over time**: if the noise floor creeps but no single
  PR regressed, refresh via the procedure above rather than raising the
  threshold.
