<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Generating a dataset in multiple files

To split large tables and load them in one run, set the file count.

TPC-DS OBT and TPC-DI have an extra requirement: their source files are split during generation
only if the installed `benchbox-datagen` accepts `parts` in `write_source_files`. Without that
support, a TPC-DS OBT run that requests two or more parts stops with this error:

```text
Splitting TPC-DS OBT requires a benchbox-datagen build with write_source_files(parts=...). Install a compatible build or omit the parts setting.
```

TPC-DI reports no error. It generates its source files whole and can still split inputs when it
prepares them for loading. The TPC-H example below does not depend on this support.

```bash
benchbox run --platform duckdb --benchmark tpch --scale 0.01 --phases generate,load \
  --table-format parquet --file-layout parts=2 --output ./data
```

A run with `--table-format` keeps its data in a folder of its own, named for the format, such
as `./data/tpch_sf001__format_parquet`, so it never shares files with a delimited run.

Omit `--table-format parquet` for native delimited files. BenchBox loads the files listed in
the manifest. No separate verification step is needed. Small reference tables such as `nation`
and `region` stay whole. With a sort or partition layout, the count applies to organized tables
only. Omit `--file-layout` to keep the usual file counts.

## TPC-DS OBT and TPC-DI source files

Use the same `--file-layout` option for these benchmarks. For example:

```bash
benchbox run --platform duckdb --benchmark tpcds_obt --scale 0.01 --phases generate,load \
  --table-format parquet --file-layout parts=2 --output ./data
```

TPC-DS OBT keeps generation order. BenchBox reads the numbered Parquet or delimited files
listed in the manifest. Sorting, partitioning and clustering are not supported. In Python,
pass `data_organization={"parts": 2}` to `TPCDSOBT`.

For TPC-DI, request `--file-layout parts=2` without a table format or compression for plain
text. In Python, pass `data_organization={"output_format": "text", "parts": 2}` to `TPCDI`.
At supported whole-number scales starting at 3, the native generator can split six historical inputs: `Trade`,
`TradeHistory`, `CashTransaction`, `HoldingHistory`, `WatchHistory` and `DailyMarket`.
BenchBox prepares the remaining layout at load time. Incremental batches stay whole.
If you generate and load separately, specify the same layout both times. A TPC-DI run with
an input layout is not a standard result.

## Independent workers

Use `--datagen-part` when you want to assign
work independently or retry just one slice. You or your scheduler start the workers. BenchBox does
not start them for you.

The measurements used one machine. In a TPC-H scale 10 run with four parts and benchbox-datagen 0.4.6,
the ordinary writer took 20.6 seconds. Four workers took 24.1 seconds plus 3.6 seconds for verification.
These results do not establish a speedup or verify that locks work across machines.

If workers share a directory, its filesystem must support advisory locks visible to every worker and
atomic renames. An object-store prefix is not a shared directory. For delimited data you can instead
copy each worker's files and stamps into one directory before verification.

## Workflow

1. Choose the part count `N` once for the whole dataset. Every node must use the same benchmark, scale factor and `N`.
2. On each node, write that node's parts into the same directory:

   ```bash
   benchbox datagen --benchmark tpch --scale 100 --datagen-part 3/8 --output ./data/tpch_sf100
   ```

   Parts write delimited files (`lineitem.tbl.3`, ...) into the same directory `benchbox run --output` reads: the
   `--output` path, with `<benchmark>_sf<scale>` appended unless it already ends with that name. The command prints the
   directory it wrote.
3. When every worker finishes, verify the assembled directory once. For Delta Lake and Iceberg, keep
   the original shared path; do not copy the files.

   ```bash
   benchbox datagen --verify-parts ./data/tpch_sf100
   ```

   Verification passes when parts 1 to `N` are all present, every stamp agrees on benchmark, scale, seed, options,
   library version and `N`, the listed files exist with the recorded sizes, the per-table row sums equal the library's
   row counts, and the library's pinned `parts/<N>/<scale>` boundary case (where it defines one) matches the installed
   library. Each defect is reported by name. On success it writes `_datagen_manifest.json`.
4. Load as usual: `benchbox run --platform <platform> --benchmark tpch --scale 100 --output ./data/tpch_sf100`.

A directory that holds part stamps without a manifest from `--verify-parts` is refused by `benchbox run` with an error
that names the missing verification, so a half-assembled set is never loaded or regenerated over.

## If a worker stops unexpectedly

Retry the interrupted assignment and verify the assembled set. A killed worker may leave a hidden
`.part-attempt-*` directory. Verification ignores it, but `replace-part-set` refuses to switch
datasets while any such directory exists.

Workers release the publication lock while they generate files. An idle lock, directory age or
a process ID on one machine cannot tell you whether another worker is using the directory.
BenchBox therefore leaves it alone.

1. Stop readers, workers and scheduled retries on every host.
2. Check the exact directory named in the refusal. If you cannot confirm it belongs to the
   interrupted attempt, leave it in place. Never follow a link or use a wildcard to move files.
3. Move only that directory to a private location outside all datasets and backups. Leave the
   replacement journal, manifest, stamps, lock files and published table directories in place.
4. If a replacement was interrupted, resume it with `replace-part-set --recover` now. Recovery
   also refuses leftover staging. If it reports another attempt, repeat the checks above.
5. Verify the resulting datasets with `benchbox datagen --verify-parts DIR`. If no replacement
   had started, verify both sets before trying the replacement again.

## Syntax

| Form | Meaning |
|---|---|
| `K/N` | Part `K` of `N` (1-based) |
| `A-B/N` | Consecutive parts `A` through `B` of `N` in one run |

`N` is at least 2 and `1 <= A <= B <= N`. Tables the library cannot split (for example the TPC-H `nation` and `region`
tables) are written whole by whichever run includes part 1.

## Assigning ranges

The number of parts need not equal the number of cores or workers. For example, split 32 parts
among four workers by assigning `1-8/32`, `9-16/32`, `17-24/32` and `25-32/32`. Start the second worker with:

```bash
benchbox datagen --benchmark tpcds --scale 1000 --datagen-part 9-16/32 --output ./data/tpcds_sf1000
```

The union of all nodes' output is the single-machine `N`-part run, byte for byte.

## Choosing compression and generator options

Every worker must make the same choices. A worker whose format, codec, level, seed or options differ from the
parts already in the directory stops before it writes. Repeat the choices when you load the verified set.
A run that asks for something else is refused and leaves the files alone.

Delimited parts are uncompressed unless you ask for Zstandard:

```bash
benchbox datagen --benchmark tpch --scale 100 --compression zstd --datagen-part 3/8 --output ./data/tpch_sf100
```

The files are named `lineitem.tbl.3.zst` and so on. They have the same bytes as an ordinary `N`-part run with the same
codec. Add a level from 1 to 22 with `zstd:9`. BenchBox records the level as you wrote it, so `zstd` and `zstd:3` do not
match even though 3 is the default level. `BENCHBOX_NO_COMPRESSION` turns compression off, as it does for ordinary runs.

Generator options go through `benchbox run`, which takes `--benchmark-option`:

```bash
benchbox run --benchmark tpch_skew --scale 1 --phases generate --benchmark-option skew_preset=heavy \
  --datagen-part 1/4 --output ./data/tpch_skew_sf1
benchbox datagen --verify-parts ./data/tpch_skew_sf1
benchbox run --platform duckdb --benchmark tpch_skew --scale 1 --benchmark-option skew_preset=heavy \
  --output ./data/tpch_skew_sf1
```

| Benchmark | Options that parts accept |
|---|---|
| `tpch_skew` | `skew_preset`: `none`, `light`, `moderate` (default), `heavy`, `extreme` or `realistic` |
| `vector_search` | `dimensions` (default 128) |
| `tsbs_devops` | `num_hosts`, `duration_days`, `interval_seconds`, `start_time`, `seed` |
| `flightdata` | `seed` |

`--seed` works for `tsbs_devops` and `flightdata` too. Any other option is refused.

## Delta Lake and Iceberg parts

Add `--format delta` or `--format iceberg` to write each part as Parquet files for that table format:

```bash
benchbox datagen --benchmark tpch --scale 100 --format iceberg --datagen-part 3/8 --output ./data/tpch_sf100
benchbox datagen --verify-parts ./data/tpch_sf100__format_iceberg
benchbox run --platform duckdb --benchmark tpch --scale 100 --table-format iceberg --output ./data/tpch_sf100
```

Workers only write data files and a receipt for each one. No table exists until one `--verify-parts` run has checked
every part. That run commits each table and writes `_datagen_manifest.json` last. Committing registers the files as
they are; it does not read or rewrite them. Each table is committed separately, so do not read the directory until the
command succeeds.

- Every worker must write to the same local or shared POSIX directory. Unlike delimited parts, these files cannot be
  gathered by copying, and a verified dataset cannot be moved or used with `benchbox replace-part-set`. Object stores
  and catalogs are not supported.
- To choose a codec, add `--compression snappy`, `gzip`, `zstd` (the default) or `none`. These codecs take no level.
  `benchbox run` also accepts `--table-format iceberg:snappy`. All parts must use the same format and codec.
- Parts keep the generator's row order. To sort, cluster or partition a table, generate the whole dataset in one run.
- Delta Lake has no time-of-day type, so `coffeeshop` parts need Iceberg.

If `--verify-parts` reports a missing or damaged file, run that part again and then verify again. Only the damaged file
is replaced, as a new table version. If `--verify-parts` is interrupted, run it again: it finishes the same version. If
table metadata was changed by another tool, verification fails and leaves the table alone. Generate into a new
directory in that case.

Replaced files and older table versions stay on disk, because earlier snapshots still refer to them. BenchBox does not
delete them. Allow for the extra space when you repair parts, and do not vacuum or expire snapshots in a directory you
intend to repair again.

## Moving converted CoffeeShop Iceberg data to a typed `order_time`

CoffeeShop Iceberg data now stores `order_time` in `order_lines` as `time` (microseconds). Earlier versions converted it
from delimited files and stored it as a string. BenchBox reuses such a converted dataset as it is and does not migrate
it. To get the typed column, generate into another directory, so that the original stays available:

```bash
benchbox run --platform duckdb --benchmark coffeeshop --scale 1 --phases generate --table-format iceberg \
  --output ./data/coffeeshop_typed
```

Do not use `--force` on the old directory. Check any query or tool that reads `order_time` as a string before you switch
to the new directory. Delta Lake has no time-of-day type, so ordinary Delta data is still converted as before.

## Supported and refused requests

`benchbox datagen` and `benchbox run --phases generate` accept and refuse the same formats and codecs. A refused
request creates no files.

| Output | Ordinary generation | With `--datagen-part` |
|---|---|---|
| Native delimited text (omit the format) | Yes; `zstd`, `gzip` or uncompressed | Yes; `zstd` or uncompressed |
| Parquet | Yes | No |
| Delta Lake, Iceberg | Yes | Yes |
| CSV, JSON | No | No |

`semi_structured`, `transaction_primitives` and `write_primitives` cannot generate Delta Lake or Iceberg tables.
Choose Parquet for them or omit the format.

With `--format delta` or `iceberg`, `benchbox datagen --compression` always sets the codec inside the tables. Data
Vault converts its tables from text files, so there `benchbox run --compression` compresses the text files; use
`--table-format delta:gzip` to set the table codec.

If you omit the format, you get the benchmark's native text: `.tbl`, `.dat` or `.csv`, depending on the benchmark.

Supported benchmarks for `--datagen-part` are `tpch`, `tpcds`, `ssb`, `tpch_skew`, `h2odb`, `vector_search`,
`coffeeshop`, `clickbench`, `joinorder_synthetic`, `amplab`, `tsbs_devops` and synthetic `flightdata` below scale 0.1.

`--datagen-part` also refuses:

- TPC-DI and TPC-DS OBT, which the library generates as source files. Split them with `--file-layout parts=N` in one run.
- NYC Taxi at any scale, and FlightData at scale 0.1 or above. These download source files, and part mode never
  substitutes synthetic data for a download. Below scale 0.1, FlightData parts are synthetic and are recorded that way.
- Sorting, clustering, partitioning and `--file-layout`. Workers keep the generator's row order, so any layout that needs
  the whole table must be generated in one run.
- `--timeout`, `--force`, `--dry-run`, the legacy backend, and any `--phases` other than `generate`.

It requires `--output` on a local or shared filesystem.

### If a script used `--format csv` or `--format json`

Earlier versions of `benchbox datagen` printed a note and wrote the default format instead. They now stop with an error.
Remove `--format` to keep the files you were getting, or choose `parquet`, `delta` or `iceberg`. Ordinary
`--format delta` and `--format iceberg` no longer need `--datagen-part`.

Workers stage a range before publishing its parts. Only a published stamp records completed work.
After an interruption, retry the missing parts or repeat the original range. For example, `3/8` can
be retried independently after `1-4/8`. Finish writing before verification and loading.
Given the same inputs, library and part count, the names, lengths and bytes are identical across assignments.
A retry compares SHA-256 as well as size. It leaves matching files and timestamps alone, stages missing or
damaged files and replaces them only if they match the recorded output. Verify the assembled directory again.
For different inputs or a different part count use a fresh directory. Do not use `--force` to replace a part set.

## Replace a complete dataset offline

Build and verify a sibling directory first. Allow space for both sets. Stop readers and writers of both,
and obtain the SHA-256 of the current `_datagen_manifest.json` before approving the switch.

```bash
digest=$(shasum -a 256 ./tpch_sf1/_datagen_manifest.json | cut -d' ' -f1)
benchbox replace-part-set ./tpch_sf1 --with ./staged_sf1 --expect-manifest-sha256 "$digest" --readers-stopped
```

The command retains the old directory as a backup. After an interruption keep both sets offline and use
`benchbox replace-part-set ./tpch_sf1 --recover complete --readers-stopped` or substitute `rollback`
to restore the old layout. Do not remove the journal manually.

## Spark

For delimited files, assign logical parts to Spark tasks, not to executor IDs. Each executor needs the same
BenchBox and generator versions and the same shared directory. With an existing Spark session `spark`:

```python
def write_part(k):
    from pathlib import Path
    from benchbox.core.native_parts import generate_part_slice, parse_part_spec

    generate_part_slice("tpch", 1, Path("/shared/tpch_sf1"), parse_part_spec(f"{k}/4"))

spark.sparkContext.parallelize(range(1, 5), 4).foreach(write_part)
```

After the action succeeds, run `benchbox datagen --verify-parts /shared/tpch_sf1` once. A killed task can
leave a hidden `.part-attempt-*` directory. It is not published data. Retry the failed part; never remove
staging while workers are active. Before an offline switch, stop all workers, verify the set and move any
abandoned staging directories outside both datasets.

For Spark-managed Parquet, follow the [Arrow recipe](https://github.com/BenchBox-dev/benchbox-datagen#spark).
Spark chooses the file names and layout. Compare rows, not Parquet bytes. Do not use `--verify-parts` on that output.

To reproduce the local qualification with Java 17 and PySpark, run
`make heavy-run CMD='uv run -- python _project/scripts/qualify_part_set_spark.py'` from the BenchBox checkout.
The two local executor JVMs exercised task failure and retry. DuckDB compared all eight TPC-H tables
at scale 0.01 in both directions, including duplicate rows. This was not a multi-host test.

Run this check and `_project/scripts/measure_part_sets.py` manually when you need local evidence.
The Spark check starts multiple JVMs, and the measurement writes and rereads full datasets. Neither
is needed to generate or verify your own data.
