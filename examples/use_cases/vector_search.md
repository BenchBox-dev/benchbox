# Which vector search should I use?

These experiments use the standard Vector Search benchmark to compare exact,
filtered and indexed retrieval. The data is synthetic. Use it to compare
engines, settings and versions. It does not predict recall on your embeddings
or the relevance of the results.

## Where does it run?

| Workload | Platforms |
|---|---|
| Exact SQL queries (Q1 to Q4 and Q6) | SQL platforms without a known Vector Search failure. BenchBox names the reason when it refuses one. |
| Exact DataFrame queries | pandas, Polars and PySpark |
| Indexed query (Q5) | DuckDB with VSS, and PostgreSQL with pgvector already enabled |

Q5 runs only when the query plan shows that the index is used. Otherwise it is
skipped, with a reason. Do not rank DuckDB and PostgreSQL Q5 results together:
they use different indexes.

BenchBox never installs or enables an extension. On PostgreSQL, run
`CREATE EXTENSION vector` in an empty target database first. If BenchBox creates
the database, or replaces it with `--force datagen`, run the command in
`template1` instead, because new databases copy their extensions from there.

## 1. Can I run the workload locally?

Run these commands from a BenchBox checkout. Keep the files in a new directory,
so that no existing database affects the result. The first command writes SQL
without running it.

Use native tables on DuckDB and MotherDuck. External CSV and Parquet views
do not preserve the fixed-width vectors these queries require.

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

Keep this shell open for the later commands. Use a new label whenever you change
an input. Each label has its own data, database and results.

## 2. How good is the index?

Install VSS once for your DuckDB version and user account. This downloads an
extension:

```bash
uv run -- python -c 'import duckdb; duckdb.connect().execute("INSTALL vss")'
vector_run indexed 0.01 64
uv run -- python examples/use_cases/vector_results.py "$work"/indexed/results/vector_search_*.json
```

The report compares Q1 (exact) with Q5 (indexed) and gives:

- **Mean recall@10** over all 100 generated probes. Eight of the ten true
  neighbors found is a recall of 0.8.
- **Lowest probe recall.** A good mean can hide probes that the index serves
  badly.
- **Table copy and index build time**, which Q5 latency excludes.

BenchBox scores recall after the timed queries, so scoring does not change the
timings. Q5 times one fixed probe, one query at a time. Its queries per second
are not concurrent capacity. A result has no p95 with fewer than 20 samples and
no p99 with fewer than 100.

To see the neighbor IDs behind a score, run this untimed check:

```bash
uv run -- python examples/use_cases/vector_search.py --dimensions 64
```

## 3. Does metadata filtering change retrieval?

Q1 ranks every row. Q3 ranks only `category_01`, with the same probe and result
size. Compare their latency to see whether scanning fewer candidates offsets the
filter. The check in section 2 also confirms that every returned ID belongs to
the allowed categories.

Q6 is not a direct comparison. It admits three categories, and it also uses a
different probe and returns 20 rows. No query combines a filter with the index.

## 4. What does a wider embedding cost?

```bash
for width in 128 384 768 1536; do
  vector_run "width-$width" 0.01 "$width" || break
done
```

Scale sets the size of the data, not the number of rows. At scale 0.01 the
embeddings total about 5 MB at every width from 64 to 1,536, so wider vectors
mean fewer rows. Read `tables.vectors.rows` in each result. This compares widths
at equal data size. It does not isolate the effect of width at equal row count.
Generated vectors also cannot show how width affects recall on real embeddings.

## 5. When does building an index pay off?

```bash
for sf in 0.01 0.05 0.1; do
  vector_run "scale-$sf" "$sf" 128 || break
done
```

Check first that recall meets your target. Then read these values from
`benchmark.vector_search` in each result:

1. Add `table_copy_ms` and `index_build_ms`. This is the setup cost.
2. Subtract the Q5 median latency from the Q1 median. This is the saving per
   lookup.
3. Divide the setup cost by the saving, and round up.

PostgreSQL includes `ANALYZE` in `index_build_ms`. DuckDB stops the timer
when the index is built. Use the setup cost for each engine separately.

For example, 200 ms of setup and a saving of 0.5 ms per lookup break even after
400 lookups. If Q5 is not faster, the index never pays for itself. That is
common on small data, where an exact scan can beat the index.

Do not read a fast Q5 as a win if its recall is low. Recall on this synthetic
data falls as the data grows, because the vectors point in random directions and
the index settings stay at their defaults. Real embeddings usually have more
structure, so measure recall on your own data.

## 6. Tune the Q5 index

A tuning file can set three HNSW values for Q5 on DuckDB and PostgreSQL. Save
this as `hnsw.yaml` and pass `--tuning hnsw.yaml`:

```yaml
primary_keys: {enabled: false}
foreign_keys: {enabled: false}
platform_optimizations:
  hnsw_settings:
    ef_search: 512
    m: 32
    ef_construction: 200
```

| Setting | Effect | DuckDB range | PostgreSQL range |
| --- | --- | --- | --- |
| `ef_search` | Candidates examined per search | 1 to 10,000 | 10 to 1,000 |
| `m` | Links per vector in the index | 2 to 100 | 2 to 100 |
| `ef_construction` | Candidates examined while building | 1 to 10,000 | 4 to 1,000, and at least twice `m` |

PostgreSQL needs `ef_search` of at least 10 to return Q5's ten neighbors.
When you omit it, BenchBox uses the engine default, not a session override.
BenchBox restores the prior setting after Q5.

Higher values usually raise recall and cost time. Keep primary keys disabled
as shown, because a tuning file otherwise enables them and changes Q1 to Q4 and
Q6 as well.

BenchBox reads each value back from the engine and fails Q5 if it differs. The
Q5 revision in the result names the settings, so `benchbox compare` never mixes
runs that used different ones. Read every Q5 latency with its own recall.

## 7. Did a DuckDB upgrade cause a regression?

Run the same command in two isolated environments, one for each DuckDB version,
with the matching VSS build. Use `--iterations 20`. Change nothing else. Save
the main JSON paths as `baseline` and `candidate`:

```bash
uv run -- python examples/use_cases/vector_results.py "$candidate" \
  --baseline "$baseline" --max-recall-loss 0.05
uv run -- benchbox compare "$baseline" "$candidate" --fail-on-regression 10%
```

The first command checks recall and the second checks timing. Neither covers the
other. Exit 0 means within the limit, 1 an error, 3 a regression, and 4 that the
runs cannot be compared. The recall check needs at least ten samples per query,
and matching data, settings, seeds and probe counts.

Repeat each run a few times before you trust a small difference. A skipped Q5 is
missing evidence, not a recall of zero.

When you finish, delete only the temporary directory printed in section 1.
