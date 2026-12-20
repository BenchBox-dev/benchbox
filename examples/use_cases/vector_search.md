# Which vector search should I use?

Use the scripts from the same checkout as BenchBox. These examples target the
verified HNSW workload on `develop`, not 0.5.1, where Q5 repeated Q1. Run the
commands from the repository root in Bash with `uv` installed. The DuckDB
examples need no server, credentials or downloaded embedding corpus.

## Choose a workload

Q1 returns ten cosine neighbors. Q2 orders by increasing Euclidean distance.
Q3 limits cosine search to one category and Q6 uses three categories and a
different probe. Q4 returns up to 100 neighbors. All five are exhaustive:
expect the smaller of the limit and the number of eligible rows, including
zero when nothing matches. Only Q5 measures approximate retrieval. It needs
ten distinct exact neighbors from Q1, not the larger Q4 result.

| Execution surface | Exact queries | Indexed Q5 |
|---|---|---|
| DuckDB 2.0.1 | Native arrays | VSS 3685131eac, verified `HNSW_INDEX_SCAN` |
| PostgreSQL 18.6 | pgvector 0.8.7 enabled in the target database | Cosine HNSW `Index Scan` on a temporary copy |
| ClickHouse server 26.8.46.6 | `Array(Float32)` | Skipped |
| pandas 3.0.5, Polars 2.1.0, PySpark 4.2.0 | Native operations over typed arrays | Skipped |
| Other renderable SQL dialects | Preview only; rendering does not establish execution support | Not verified |

Previews retain known load restrictions. A PostgreSQL-compatible dialect does
not establish pgvector support. BenchBox does not enable the extension.
Schema 2.15 stores PostgreSQL's extension version, index method and operator
class separately from DuckDB evidence. Earlier DuckDB results keep their
original meaning. Never combine the two Q5 revisions in a ranking.

Run native DataFrames with the corresponding dependencies installed, using
a different output directory for each engine. PySpark needs a local JVM.

```bash
for engine in pandas-df polars-df pyspark-df; do
  dir=$(mktemp -d)
  BENCHBOX_OUTPUT_DIR="$dir" BENCHBOX_RESULTS_DIR="$dir/results" \\
    uv run --no-sync -- benchbox run --benchmark vector_search --platform "$engine" \\
    --mode dataframe --scale 0.01 --benchmark-option dimensions=64 \\
    --phases generate,load,power --iterations 1 --seed 42
done
```

### Compare indexed retrieval on the same inputs

Use a disposable local PostgreSQL database with pgvector already enabled.
Set `BENCHBOX_POSTGRES_DSN` through your environment, not a shared command
history. Install the PostgreSQL client dependencies and DuckDB VSS first.
Run the [paired study](vector_engine_study.py) from the checkout:

```bash
out=$(mktemp -d)
for n in 1 20 100; do
  uv run --no-sync -- python -m examples.use_cases.vector_engine_study "$out/$n.json" --probes "$n"
done
```

The study checks both loaded datasets at scale 0.001 and width 64, then runs
a first pass and a repeat with seed 42. Each lookup times execution through
fetch. Copy, index build, plan inspection and independent distance checks
are outside lookup latency. The first pass is not a cold-cache measurement.
PostgreSQL includes client transport while DuckDB is in process. Serial QPS
is the number of completed lookups divided by their summed lookup time,
not concurrent throughput. A missing plan, incomplete result or ambiguous
tenth neighbor stops the comparison. Use at least 20 distinct first-pass
probes for p95 and all 100 for p99. Repeats never increase that count.
The paired files are not standard benchmark bundles or DuckDB-only studies.

A local run used 1,986 vectors of width 64, one DuckDB thread, one PostgreSQL
session without parallel workers and the default HNSW settings. The PostgreSQL
server ran in a local two-CPU, 3 GiB container. Both engines completed all
242 lookups. For the 100 distinct first-pass probes:

| Engine | Recall@10 | Median ms | p95 ms | p99 ms | Serial lookups/s |
|---|---:|---:|---:|---:|---:|
| DuckDB | 0.976 | 0.342 | 0.387 | 0.425 | 2,875 |
| PostgreSQL | 0.952 | 0.800 | 1.449 | 1.507 | 1,200 |

Both engines returned all ten neighbors for probe 1. The 20-probe subset
had mean recall 0.980 and 0.945 respectively. The 100-probe repeat had
unchanged recall and rates of 2,934 and 965 lookups/s. These are small
synthetic examples, not engine rankings. They do not establish how much
memory a larger index needs or whether the index is faster than a scan.

## 1. Can I run the workload locally?

Start with 64 dimensions and scale 0.01. Keep the files in a new directory so
no existing database can affect the result. The preview writes SQL and schema,
not timings. Look for Q1 through Q6; the temporary Q5 table exists only during
execution.

```bash
work=$(mktemp -d)
echo "$work"
vector_run() {
  local dir="$work/$1"
  BENCHBOX_OUTPUT_DIR="$dir" BENCHBOX_RESULTS_DIR="$dir/results" \
    uv run -- benchbox run --platform duckdb --benchmark vector_search \
    --mode sql --phases generate,load,power --scale "$2" \
    --benchmark-option dimensions="$3" --compression zstd:3 \
    --iterations 3 --seed 42 "${@:4}"
}
vector_run preview 0.01 64 --dry-run "$work/preview/sql"
vector_run small 0.01 64
```

Keep this shell for the later commands. The CLI prints the path to the main
JSON file. Each new run label isolates its data, database and result files.
Use a fresh label when changing an input. The seed controls query generation;
these queries use fixed probes, not a fresh random probe per iteration.

## 2. Which neighbors did the index miss?

For indexed search, install VSS **once**, if allowed, in the same DuckDB
version and user account. This optional step downloads an extension:

```bash
uv run -- python -c 'import duckdb; duckdb.connect().execute("INSTALL vss")'
```

If you installed VSS after the first run, use `vector_run indexed 0.01 64`
for a new result. Otherwise the first run suffices. Without VSS or a verified
index scan, Q5 is skipped. That means *unknown* recall, not zero.

```bash
uv run -- python examples/use_cases/vector_search.py --dimensions 64
```

This separate, untimed inspection creates and removes its own temporary data.
It prints exact IDs and checks the categories, then lists the IDs shared by
Q5 and the independently computed exact top ten. Eight shared IDs means
recall@10 of 0.8, regardless of order. A rebuilt index may return different
neighbors. Use the CLI bundle, not the inspection script, for timings.
Allow memory for a temporary copy of the embeddings and the HNSW index.

### Does the result hold across probes?

Use [the probe study](vector_probe_study.py) for a paired, single-threaded
DuckDB experiment. The standard benchmark still uses probe 1. Run this
separately, with VSS already installed:

```bash
uv run -- python examples/use_cases/vector_probe_study.py "$work/cohort.json" --probes 100 --passes 2 --seed 42
uv run -- python examples/use_cases/vector_probe_study.py "$work/repeat.json" --probes 100 --passes 2 --seed 42 --baseline "$work/cohort.json"
```

One probe always selects ID 1. From 2 to 100, the seed selects distinct IDs
without replacement from the 100 generated probes. The data seed stays 42.
The file records the actual order in each pass. An exact scan on the original
table supplies the ten reference IDs for each lookup. The approximate query
uses a separate copy and a verified HNSW plan. Each timer includes executing
SQL and fetching rows, not setup, plan checks or scoring. The exact query
always runs first, so this is not a cold-cache or concurrency test.

Compare first-pass recall and latency with later passes, then check individual
probes. Only the first pass reports p95 with at least 20 distinct successes
and p99 with 100. These are descriptive order statistics, not confidence
bounds. Check `missing_probes`: failed and skipped lookups contribute no
samples. Without VSS the study records a skip, not a zero. The standard
Q5 also skips when fewer than ten vectors exist.
Each successful attempt has equal weight. Recall counts the overlap with
the ten IDs DuckDB actually returns, without extra credit for tied scores.
Inspect ties at the cutoff before interpreting a difference.

The `vector-probes-v1` file records attempts, not a standard BenchBox score.
Use `--baseline` only for complete runs of the same plan, data and environment
on the same host. It refuses mismatched inputs. Do not feed these files to
`benchbox compare` or pool them with standard Q5 results.

## 3. Does metadata filtering change retrieval?

Imagine retrieving passages for a RAG application. Q1 ranks all rows. Q3
ranks only `category_01` with the same probe and top ten. The script checks
that returned IDs belong to the allowed set and reports its size. Compare
Q1 and Q3 latency to see whether scanning fewer candidates offsets filtering.
Q6 admits three categories but also changes to probe 2 and top 20. Do not
attribute its timing difference solely to filter selectivity. Neither query
tests authorization, real document relevance or generated answer quality.

## 4. What does a wider embedding cost?

```bash
for width in 128 384 768 1536; do
  vector_run "width-$width" 0.01 "$width" || break
done
```

Read `tables.vectors.rows` and `benchmark.data_generation_hash` from each
bundle. At 10,000 rows the float components alone range from about 5 to 61 MB
(rows × width × 4 bytes), before storage, copies and index overhead. Record
actual disk use with `du -sh "$work"/width-*`. Compare Q1 timings at equal
row counts on the same machine. If your generator changes row counts with
width, this is a fixed-scale study, **not** an isolated width effect. Do not
pool different corpus identities as repeat measurements.

## 5. When does building an index pay off?

```bash
for sf in 0.01 0.02 0.05; do
  vector_run "scale-$sf" "$sf" 64 || break
done
```

For each corpus check the recall target first, then compare Q1 and Q5. Q5
latency excludes copying, indexing and the exact reference. The bundle does
not isolate build cost. If you independently measure incremental setup `B`
ms, divide it by the positive mean saving per lookup in ms and round up.
For example, a hypothetical 200 ms build and 0.5 ms saving break even after
400 lookups. With no saving there is no crossover. Without a measured build
cost or verified Q5 there is no measured break-even point. Do not subtract
query times from total run time: that includes unrelated work.

## 6. How do I read a result?

Pass the main JSON path printed by the CLI, not a plan or tuning sidecar:

```bash
uv run -- python examples/use_cases/vector_results.py "$work"/small/results/vector_search_*.json
```

If there are multiple files, supply one main file explicitly. The script uses
the BenchBox result loader and validator and reports successful measurements,
not warmups. Q2 measures L2 instead of cosine on unit vectors. Q4 changes the
result size from 10 to 100. Neither is the recall reference.

A development run with DuckDB 2.0.1, benchbox-datagen 0.4.2, 10,000 vectors,
64 dimensions and three measurements per query produced these values:

| Query | p50 (ms) | What to compare |
| --- | ---: | --- |
| Q1 | 0.700458 | Exact cosine top ten |
| Q2 | 0.625500 | Different distance operator |
| Q3 | 0.522958 | One category |
| Q4 | 0.715583 | Larger result |
| Q5 | 0.671875 | Verified HNSW, recall@10 0.80 |
| Q6 | 0.712750 | Different probe, filter and limit |

Q1/Q5 was about 1.04. That small difference does not establish a speedup.
The 1,495 queries/s reported for Q5 is a serial rate for one repeated probe,
not concurrent capacity. Three samples cannot establish tail latency. The
run predates revision stamping; the script deliberately withholds the ANN
comparison for unstamped files. Use freshly generated bundles for comparisons.

## 7. Did a DuckDB upgrade cause a regression?

Repeat the small run with `--iterations 10` **instead of 3** in isolated
environments with the same BenchBox revision and corresponding VSS builds.
Save each main JSON path as `baseline` and
`candidate`. Verify `platform.engine_version` differs as intended. Match the
hardware, threads, data hash, scale, width, phases, tuning, sample counts and
query revisions first. Missing provenance means the comparison is inconclusive.

```bash
uv run -- python examples/use_cases/vector_results.py "$candidate" \
  --baseline "$baseline" --max-recall-loss 0.05 &&
  uv run -- benchbox compare "$baseline" "$candidate" --fail-on-regression 10%
```

The example first checks recall on verified size-scaled power runs. It requires
all requested Q1 and Q5 samples (at least ten each), matching data and query
revisions, recorded seeds, resources and run settings. If both files omit a
seed, verify it from the run commands. Check the actual host, VSS builds
and cache conditions yourself. Comparing a file to itself is a
control, not evidence about an upgrade. The example exits 3 for excess loss,
4 for unavailable samples or differing run settings, 1 for invalid input or
unverified provenance and 2 for invalid arguments. A timing warning about
different data can accompany exit 0; never treat it as proof of a match.

For example, the released 0.6.0 wheel with DuckDB 2.0.1 and benchbox-datagen
0.4.5 produced 19,865 vectors at SF 0.01 and width 64. The three-sample
Q1 and verified Q5 p50s were 1.155792 and 0.726125 ms (1.59×), with recall
0.90 and 1,319 serial Q5 queries/s. This illustrates the report, not a
regression verdict. The gate rejects that sample size. The nearest-rank
p50 of 1 and 9 ms is 1 ms, not their arithmetic median of 5 ms.

The timing gate can flag a slowdown above 10% or lost query coverage. Exit 3
means regression, 4 means incomparable, and 1 indicates an error. Exit 0 does
not certify recall or p99. Inspect which queries were comparable: historical
exact Q5 and current indexed Q5 must not be compared. Check Q1 independently.

Set a separate quality tolerance before running. For example, with a maximum
absolute recall loss of 0.05, 0.80 to 0.75 is at the limit; 0.80 to 0.70
fails even if latency improves. A skipped Q5 is missing evidence. Repeat
suspected regressions with more measurements and inspect plan and environment
changes before drawing conclusions. Save the bundles you need, then remove
only the temporary directory printed in step 1.
