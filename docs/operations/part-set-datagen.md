<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Generating a dataset in parts on several nodes

`benchbox datagen --datagen-part` writes one slice of a native dataset, the way `dsdgen -PARALLEL n -CHILD k` and
`dbgen -C n -S k` do. Run it on as many nodes as you like into one shared directory, check the assembled set with
`benchbox datagen --verify-parts`, then load that directory like any single-machine dataset.

## Workflow

1. Choose the part count `N` once for the whole dataset. Every node must use the same benchmark, scale factor and `N`.
2. On each node, write that node's parts into the same directory:

   ```bash
   benchbox datagen --benchmark tpch --scale 100 --datagen-part 3/8 --output ./data/tpch_sf100
   ```

   Parts write delimited files (`lineitem.tbl.3`, ...) into the same directory `benchbox run --output` reads: the
   `--output` path, with `<benchmark>_sf<scale>` appended unless it already ends with that name. The command prints the
   directory it wrote.
3. Gather every node's files into one directory (a shared mount, or copy the files; stamps travel with them) and verify:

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

## Using every core on a node

With `n` nodes of `c` cores each, split into `N = n * c` parts and let node `k` (1-based) write parts
`(k-1)*c + 1` through `k*c`:

Node 2 of 4 with 8 cores each uses `N = 32` and parts 9 through 16:

```bash
benchbox datagen --benchmark tpcds --scale 1000 --datagen-part 9-16/32 --output ./data/tpcds_sf1000
```

The union of all nodes' output is the single-machine `N`-part run, byte for byte.

## Delta Lake and Iceberg parts

Add `--format delta` or `--format iceberg` to write each part as Parquet files for that table format:

```bash
benchbox datagen --benchmark tpch --scale 100 --format iceberg --datagen-part 3/8 --output ./data/tpch_sf100
benchbox datagen --verify-parts ./data/tpch_sf100
benchbox run --platform duckdb --benchmark tpch --scale 100 --table-format iceberg --output ./data/tpch_sf100
```

Workers only write data files and a receipt for each one. No table exists until one `--verify-parts` run has checked
every part. That run commits each table and writes `_datagen_manifest.json` last. Committing registers the files as
they are; it does not read or rewrite them. Each table is committed separately, so do not read the directory until the
command succeeds.

- Every worker must write to the same local or shared POSIX directory. Unlike delimited parts, these files cannot be
  gathered by copying, and a verified dataset cannot be moved or used with `benchbox replace-part-set`. Object stores
  and catalogs are not supported.
- To choose a codec, use `benchbox run --phases generate --table-format iceberg:zstd --datagen-part 3/8`. All parts must
  use the same format and codec.
- Parts keep the generator's row order. To sort, cluster or partition a table, generate the whole dataset in one run.
- Delta Lake has no time-of-day type, so `coffeeshop` parts need Iceberg.

If `--verify-parts` reports a missing or damaged file, run that part again and then verify again. Only the damaged file
is replaced, as a new table version. If `--verify-parts` is interrupted, run it again: it finishes the same version. If
table metadata was changed by another tool, verification fails and leaves the table alone. Generate into a new
directory in that case.

Replaced files and older table versions stay on disk, because earlier snapshots still refer to them. BenchBox does not
delete them. Allow for the extra space when you repair parts, and do not vacuum or expire snapshots in a directory you
intend to repair again.

## What is refused

`--datagen-part` fails with an explicit error for the legacy backend, for benchmarks the library generates as source
files rather than tables (TPC-DI, TPC-DS OBT), for invalid specs, for a seed on unseeded benchmarks, and with any
`--phases` other than `generate`. It requires `--output`, and it is not a dry-run option.

Use a shared filesystem with cross-node advisory locks and atomic renames, not an object-store prefix.
Supported benchmarks are `tpch`, `tpcds`, `ssb`, `tpch_skew` (moderate), `h2odb`, `vector_search`
(128 dimensions), `coffeeshop`, `clickbench`, `joinorder_synthetic`, `amplab`, `tsbs_devops` and
synthetic `flightdata` below scale 0.1. Only `tsbs_devops` and `flightdata` accept a generation seed.
NYC Taxi and larger FlightData runs normally download source files. Part mode does not substitute synthetic
data for downloads. Use the default benchmark options. Delimited output is uncompressed.

Finish writing before
verification and loading. A range produces one stamp per part, so a retry of `3/8` after `1-4/8` works independently.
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
It uses two local executor JVMs, injects failures and compares Parquet with delimited output using DuckDB.
This does not establish multi-host filesystem behavior.
