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

## What is refused

`--datagen-part` fails with an explicit error for the legacy backend, for benchmarks the library generates as source
files rather than tables (TPC-DI, TPC-DS OBT), for invalid specs, for a seed on unseeded benchmarks, and with any
`--phases` other than `generate`. It requires `--output`, and it is not a dry-run option.

Use a shared filesystem with cross-node advisory locks and atomic renames, not an object-store prefix.
Supported benchmarks are `tpch`, `tpcds`, `ssb`, `tpch_skew` (moderate), `h2odb`, `vector_search`
(128 dimensions), `coffeeshop`, `clickbench`, `joinorder_synthetic`, `amplab`, `tsbs_devops` and
synthetic `flightdata` below scale 0.1. Only `tsbs_devops` and `flightdata` accept a generation seed.
NYC Taxi and larger FlightData runs normally download source files. Part mode does not substitute synthetic
data for downloads. Use the default benchmark options and uncompressed delimited output.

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
