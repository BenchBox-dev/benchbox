<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# ADR: High-Throughput Data Generation Boundary, Budgets, and Validation Gates

## Status

Accepted (2026-11-24); revised 2026-11-26, 2026-11-29, 2026-12-01, 2026-12-04, 2026-12-08, 2026-12-17 and 2026-12-22. Extends
`docs/internal/adr/adr-python-core-runtime.md` to cover TPC data and query
generation, streaming format conversion, provenance versioning, and the
BenchBox-owned Rust library (`benchbox-datagen`) that replaces every bundled
TPC C binary (`dbgen`, `dsdgen`, `qgen`, `dsqgen`), the C compilation
pipeline, and the pure-Python synthetic generators.

The 2026-11-26 revision makes that library the target. The accepted text
adopted the upstream `tpcgen-cli` wheel through a subprocess adapter,
vectorized synthetic generators in Python, and created a Rust repository only
after a measured budget miss. Those decisions are replaced (decisions 1, 3, 4
and 6 below); the measurements in Context remain the evidence for the
library's budgets. The same day the owner decided that the C compilation
pipeline retires only if every TPC binary goes, so query generation moves to
the library as well (decision 8). This supersedes the 2026-11-20 decision
(`tpcds-q9-generation-above-sf5000-owner-decision-20261120`) that the official
`dsqgen` is a hard external dependency. The 2026-11-29 revision reconciles the
`tpch_skew` design and memory budget, bounded-writer rules, synthetic
acceptance criteria, unsupported-option and `--official` rejection rules, and
the cross-reference to the recorded TPC distribution decision. The 2026-12-01
revision records the owner's decisions of that day: the SSB order (decision
6), the measurement hosts for the performance gate, the merge rule for library
pull requests (decision 2), and the TPC-H scales where native output differs
from `dbgen` because of a carried patch (decisions 2 and 5). The 2026-12-02
revision records the owner decision that `--official` runs use
`benchbox-datagen` like every run, superseding the earlier rejection rule
(decisions 4 and 8), the cutover of the derived TPC consumers (decision 4),
the owner decision to port TPC-DI's DIGen to the library (decision 1), and a
rewrite of the retirement scope (decision 7).
The 2026-12-07 revision removes the release waits for legacy Python and the
bundled TPC tools. Retirement depends on the evidence and compatibility
requirements in decision 7.
The TPC-DI cutover (decision 1) used an exact `benchbox-datagen` 0.3.0 pin.
That pin style is superseded by decision 10.
The 2026-12-08 revision makes `benchbox-datagen` the generator of `tpcds_obt`
(decision 9) and removes the join-based build.
The 2026-12-17 revision replaces the installed package version as the test of
output compatibility with library-exported output contracts and a range pin
(decision 10). It supersedes the exact `==` pin of `benchbox-datagen`, the
per-version scale allow-lists in decisions 5 and 9, and the exact-version match
that decision 5 requires in `manifest_datagen_is_current()`.

## Context

`docs/internal/adr/adr-python-core-runtime.md` keeps BenchBox's core harness
pure Python (`py3-none-any`) and establishes a two-step acceleration order for
non-TPC synthetic generators that hit a measured throughput or memory wall:
vectorized PyArrow/NumPy (or embedded DuckDB SQL behind the optional `duckdb`
extra) first, and a decoupled native
generator package second. That ADR left TPC-H and TPC-DS on bundled per-OS C
binaries (`dbgen` and `dsdgen` in `benchbox/_binaries/`).

Maintaining precompiled C binaries across platforms has proved fragile (for
example, an `-O2` compiler undefined-behavior regression in macOS `dbgen`
invalidated published TPC-H results), while several pure-Python synthetic
generators and the delimited-to-Parquet converter hit severe wall-time and
memory walls.

### Empirical Baselines (2026-11-23, N=1 Single Runs Under `make heavy-run`)

Measured on macOS 27.0.1 arm64 (10 CPUs, 16 GiB RAM, Python 3.11.17, PyArrow
24.0.0, DuckDB 2.0.0, DataFusion 55.0.0, `tpcgen-cli` 4.0.0) in isolated
subprocesses under `make heavy-run` (`ADMITTED`, memory pressure level 1,
5-minute host load 2.0–4.6) using `benchbox.utils.clock.mono_time()` and OS
peak RSS (`/usr/bin/time -l`). All `dbgen`/`dsdgen` baselines ran with
`parallel=1` (single process). These are `N=1` scoping baselines on a
non-quiesced development host; cutover enforcement requires 3-run medians
(`N=3`) on a quiet host.

| Benchmark | SF 1 Gen (s) | SF 1 Gen RSS (MiB) | SF 1 Out (MiB) | SF 1 Parquet Conv (s) | SF 1 Conv RSS (MiB) | Notes |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `h2odb` | 120.62 | 165.6 | 1,348.0 | 5.56 | 2,183.6 | Slowest synthetic generator; highest converter RSS |
| `tpcds` | 55.71 | 137.2 | 1,177.8 | 5.37 | 1,393.2 | Bundled `dsdgen` (`parallel=1`) |
| `tsbs_devops` | 49.99 | 313.7 | 877.3 | *(fails)* | 140.1 | 5 tables (`tags`, `cpu`, `mem`, `disk`, `net`); converter schema error |
| `tpch_skew` | 43.56 | 450.6 | 1,022.4 | 3.25 | 1,485.4 | Includes base `dbgen` (`parallel=1`) plus Python skew pass |
| `clickbench` | 43.11 | 165.7 | 526.6 | 2.18 | 1,063.6 | Synthetic generator (the only mode) |
| `ssb` | 34.99 | 279.2 | 581.6 | 2.09 | 1,257.5 | Scalar Python `random.Random(42)` |
| `vector_search` | 34.54 | 189.7 | 1,279.9 | *(fails)* | 202.3 | Converter fails on CSV header row |
| `coffeeshop` | 28.95 | 166.2 | 858.4 | *(fails)* | 141.9 | Converter ignores comma delimiter |
| `joinorder_synthetic` | 17.48 | 3,133.1 | 432.2 | *(fails)* | 141.0 | Highest generator RSS; converter schema error |
| `amplab` | 15.84 | 1,422.6 | 648.3 | 1.45 | 695.2 | Second-highest generator RSS |
| `tpch` | 12.88 | 301.8 | 1,041.5 | 3.34 | 1,478.4 | Bundled `dbgen` (`parallel=1`; SF 10 measured: 111.65 s, 301.8 MiB RSS, 10,629 MiB out) |

**SF 10 baseline scope and extrapolations (not directly measured beyond `tpch`):**

- `tpch` (`dbgen`, `parallel=1`) was measured to completion at SF 10: **111.65 s**,
  301.8 MiB peak RSS, 10,629 MiB output.
- The other eight generators (`tpcds`, `ssb`, `h2odb`, `tsbs_devops`,
  `vector_search`, `coffeeshop`, `clickbench`, `tpch_skew`) were stopped at a
  45 s safety cap during SF 10 probing; their legacy SF 10 wall times are
  unmeasured (linearly projected at ~290–1,200 s from SF 1).
- `joinorder_synthetic` (3.13 GiB at SF 1; standard `scale_options` up to 2.0,
  unbounded max), `amplab` (1.42 GiB at SF 1; standard `scale_options` up to
  1.0, unbounded max), and full-table SF 10 `BaseFormatConverter` Parquet
  conversion (1.06–2.18 GiB at SF 1) were **skipped** at SF 10 rather than
  OOM-tested because linear projection places their working sets above this
  host's 8 GiB heavy-work memory budget.

### Empirical Validation Probes (2026-11-23 and 2026-11-24)

1. **Upstream `tpcgen-cli` 4.0.0 (`datafusion-contrib/tpcgen-rs`, Apache-2.0):**
   - **TPC-H (SF 0.01, 0.1, 1.0):** All 8 tables are 100% SHA-256 byte-identical
     to bundled `dbgen` at both `--num-threads 1` and default threads once the
     trailing `|` terminator is stripped from `tpcgen-cli` output. Bidirectional
     DuckDB `EXCEPT ALL` on Parquet returns 0 rows across all 8 tables. At SF 1
     against single-process `dbgen` (`parallel=1`, 12.88 s), `tpcgen-cli` runs
     in **3.39 s** at 1 thread (**3.8x** like-for-like, 529 MiB RSS), **1.34 s**
     at default 10 threads (**9.6x**, 932 MiB RSS), and **2.52 s** for direct
     Parquet (616 MiB RSS vs 16.22 s legacy `dbgen` + convert).
   - **TPC-DS (SF 1.0, `--compat c`):** All 24 tables are 100% SHA-256
     byte-identical to bundled `dsdgen` at both 1 thread and default threads,
     with 0-row bidirectional DuckDB `EXCEPT ALL` on Parquet. Against
     single-process `dsdgen` (`parallel=1`, 55.71 s), `tpcgen-cli` runs in
     **5.13 s** at 1 thread (**10.9x** like-for-like, 31 MiB RSS), **0.91 s**
     at default 10 threads (**61.2x**, 156 MiB RSS), and **1.05 s** for direct
     Parquet (586 MiB RSS vs 61.08 s legacy `dsdgen` + convert).
   - **TPC-DS fractional sub-scales (`SF < 1.0`):** At SF 0.01 and SF 0.1,
     `tpcgen-cli` 4.0.0 uses a different fractional scaling curve than
     BenchBox's patched `dsdgen` (17/24 tables differ at SF 0.01, 15/24 at
     SF 0.1; for example `customer_demographics` stays at 1,920,800 rows and
     `store_sales` has 120,527 vs 28,810 rows). Only the 7 fixed-size tables
     match byte-for-byte.
   - **Framing, streaming, parts, refresh sets, and wheels:**
     - `--stdout` output is SHA-256 identical to file output, enabling
       single-pass trailing-`|` stripping and compression without a second disk
       pass.
     - `normalize_tbl_trailing_delimiters()` in `benchbox/core/tpch/generator.py`
       inspects only the last 3 bytes of a file. While safe for TPC-H today
       (every TPC-H table ends with a non-empty comment column), reusing it
       heuristically on TPC-DS `time_dim.dat` (where the final `t_meal_time`
       column is empty on 50,400 rows) strips the final field separator on
       already-normalized files. The adapter must strip trailing `|`
       unconditionally from `tpcgen-cli` output only.
     - `--parts N` writes nested `<table>/<table>.<part>.<ext>` paths and
       defaults to 25 TPC-DS tables (including `dbgen_version`). The adapter
       must select only the 24 benchmark tables and map chunk paths to
       BenchBox's flat layout.
     - `tpcgen-cli` 4.0.0 has no TPC-H `RF1`/`RF2` or TPC-DS `-update` refresh
       options and publishes no Windows arm64 wheel (13 wheels cover macOS
       arm64/x86_64, Linux glibc/musl, and Windows x86/x86_64).
   - **Parquet layout, schema alignment, and 2x2 timing isolation:**
     - `ConversionOptions.row_group_size` in
       `benchbox/utils/format_converters/base.py` currently defaults to
       `128 * 1024 * 1024` (134M **rows**, confusing bytes with rows), causing
       `ParquetConverter` to write **1 row group per table** (8 RGs / 303 MiB
       TPC-H; 24 RGs / 383 MiB TPC-DS). `tpcgen-cli` defaults to 7 MiB row
       groups (94 RGs / 345 MiB TPC-H; 72 RGs / 399 MiB TPC-DS).
     - **Schema alignment:** `ParquetConverter` matches BenchBox's
       `ArrowTypeMapper` (`schema.py`), which maps SQL `INTEGER` to `int64`,
       strings to `string` (`Utf8`), and bare `DECIMAL` (used in
       `benchbox/core/tpcds/schema/table_specs.yaml`) to `decimal128(15, 2)`.
       `tpcgen-cli` emits TPC-spec `int32` for `INTEGER`, `decimal128(7, 2)`
       for TPC-DS decimals, and Arrow `string_view` (`Utf8View`).
     - **Timing shift and 2x2 isolation:** At SF 1.0 on identical values
       (identical `result_digest` on both engines), Parquet-scan timings
       shifted 4.6x–9.4x (DuckDB Q1 141.4 ms to 25.5 ms; DataFusion Q6
       171.6 ms to 18.2 ms; DuckDB `store_sales` aggregation 46.4 ms to
       7.9 ms). A 2x2 isolation test on TPC-H SF 0.1 `lineitem` (DuckDB Q1,
       5-run median) separated row-group count from Arrow types:
       `leg_default_rg` (1 RG, BenchBox types) **12.94 ms** vs `leg_100k_rg`
       (7 RGs, BenchBox types) **5.14 ms**; `nat_1rg` (1 RG, `tpcgen-cli`
       types) **11.28 ms** vs `nat_7mb_rg` (6 RGs, `tpcgen-cli` types)
       **4.35 ms**. Roughly 85% of the timing shift comes from row-group count
       and ~15% from types/writer differences.
2. **Vectorized Python prototype on `h2odb` (slowest synthetic generator):**
   - Chunked NumPy + PyArrow streaming (250,000 rows per chunk, per-chunk
     deterministic `np.random.default_rng([seed, chunk_idx])`, exact Arrow
     schema match against `benchbox/core/h2odb/schema.py`) generated SF 1
     (10M rows) in **6.20 s** to Parquet (**20.3x faster** than 126.18 s
     legacy gen + convert) at **388.6 MiB** peak RSS (**5.6x lower** than
     legacy conversion), and **7.09 s** to `.tbl` (**17.0x faster**, 345.6 MiB
     RSS).
   - At SF 10 (100M rows, 5.76 GiB Parquet / 18.41 GiB `.tbl`), it completed
     in **62.14 s** (Parquet) and **71.83 s** (`.tbl`) with flat O(1) memory
     (**395.8 MiB** / **343.7 MiB** peak RSS — only +7 MiB over SF 1).
   - **Value-format and distribution verification (SF 0.01, 100k rows):**
     Prototype `.tbl` output is 36.6% larger than legacy (193 vs 141
     bytes/row) solely because Arrow CSV formatting emits fixed-width decimals
     and microseconds (`DECIMAL(18,14)` pads 4 lat/lon columns with 8 trailing
     zeros = +32 B/row; 2 `timestamp[us]` columns add `.000000` = +14 B/row; 6
     `DECIMAL(8,2)` columns pad trailing zeros = +6 B/row). Across 100k rows,
     numeric distributions match legacy closely (`avg_passengers` 1.556 vs
     1.555, `avg_trip_distance` 18.043 vs 17.999, `avg_fare` 47.61 vs 47.50,
     `avg_tip` 2.06 vs 2.08, `avg_total` 52.36 vs 52.28, `store_and_fwd_flag`
     `Y` rate 0.0502 vs 0.0479, identical `2015-01-01..2019-12-31` span).
     Production `.tbl` emission should match legacy precision formatting
     (`timestamp[s]`, 6-decimal coordinates) to avoid bloating delimited files.

## Decision

1. **Build `benchbox-datagen`, a BenchBox-owned Rust data generation library.**
   - Repository `BenchBox-dev/benchbox-datagen`, MIT licensed, one Cargo
     workspace: `benchbox-datagen-core` (generator registry, deterministic RNG,
     chunk planning, Arrow schemas from BenchBox type rules),
     `benchbox-datagen-writers` (Parquet and delimited writers) and
     `benchbox-datagen-py` (the PyO3 module).
   - Scope, built in stages: TPC-H, then TPC-DS, then SSB, then the synthetic
     generators (`h2odb`, `tsbs_devops`, `clickbench`, `tpch_skew`,
     `vector_search`, `coffeeshop`, `joinorder_synthetic`, `amplab`).
     `clickbench` is a synthetic generator only: BenchBox has no mode that
     downloads or reads the real `hits` dataset, so there is nothing to port
     or to keep for one.
   - **TPC-DI (owner decision 2026-12-02):**
     TPC-DI source data is generated by `benchbox-datagen`, which reproduces
     DIGen 1.1.0. File-for-file staging parity at scale factors 3 and 5 is
     checked against a DIGen reference run. The tracked source references
     check row counts and normalized report hashes, not staging file hashes.
     Users need no Java and no TPC download.
     `get_default_datagen_backend` returns `native` for `tpcdi`, and the
     staging manifest names `benchbox-datagen`, the library version and a
     manifest digest, with no Java, PDGF or tools-archive fields. DIGen was
     removed before BenchBox 0.6.0, so no published release shipped it
     (decision 7): TPC-DI refuses `--datagen-backend legacy` and names 0.5.1,
     the last release with the built-in Python TPC-DI generator. The port
     does not change the TPC-DI appendix SQL, which stays the query source.
     The [TPC-DI provenance record](../../../_project/decisions/tpcdi-databricks-base-provenance-2026-11-21.md)
     records separate owner decisions about shipping the unchanged tools,
     publishing audited results made with DIGen data, and shipping the
     shared appendix SQL. On 2026-12-07 the owner resolved the separate
     shipping question for the native port and decided it goes ahead.
     Retain the sourcing and licence notices and the existing audit and
     result-publication approvals. This decision is not a legal finding,
     TPC certification, or approval to publish any particular result.
   - TPC generation depends on the upstream Apache-2.0 crates `tpchgen`,
     `tpchgen-arrow`, `tpcdsgen` and `tpcdsgen-arrow` from
     `datafusion-contrib/tpcgen-rs`, pinned by exact version.
   - **Upstream gaps (owner decision 2026-11-27):** BenchBox keeps no
     divergent fork and does not wait for upstream. A gap is filled, in order
     of preference, by (a) a carried patch: at most about 200 changed lines,
     already submitted upstream, pinned by commit in a `BenchBox-dev` fork
     whose branch is the upstream release tag plus that patch only, listed in
     the library README with its upstream pull request, and removed when an
     upstream release contains it; or (b) BenchBox's own code in the library
     on upstream's public API, offered upstream, when no small patch can
     close the gap. Anything larger than a carried patch is sized and taken
     to the owner before it is written.
   - TPC-DS fractional scales (`SF < 1.0`, where `tpcgen-rs` uses a different
     scaling curve from BenchBox's patched `dsdgen`) use a carried patch that
     lets the caller supply per-table row counts (`tpcgen-rs` pull request
     677), and are byte-identical before the TPC cutover, as are TPC-H
     `RF1`/`RF2`.
   - **Carried patches in use (2026-12-01):**

     | Crate | Fork commit | Upstream | Effect |
     | :--- | :--- | :--- | :--- |
     | `tpcdsgen`, `tpcdsgen-arrow` | `BenchBox-dev/tpcgen-rs` `b4b072b` | pull request 677 | Caller-supplied scaling for TPC-DS `SF < 1.0`; output byte-identical to patched `dsdgen`. |
     | `tpchgen`, `tpchgen-arrow` | `BenchBox-dev/tpcgen-rs` `12a75b68` | pull request 679, issue 678 | Keeps four distinct suppliers per part at fractional scales. TPC-H output differs from `dbgen` for `0.0102 <= SF < 0.0241`; `dbgen` itself repeats a supplier there. |

   - **Library merge rule (owner decision 2026-12-01):** the interim rule of
     2026-11-27, under which library pull requests merged on green CI and an
     independent agent review, has ended. No `benchbox-datagen` pull request
     merges until the hosted review gate posts verdicts on that repository;
     the first gated review covers the released code.
   - TPC-DS `-update` refresh sets have no upstream counterpart. They are
     BenchBox's own generators in the library, byte-identical to `dsdgen`,
     and are used by TPC-DS maintenance runs on the native backend. Their
     parity with `dsdgen -update` is a CI gate (decision 4).
   - The query templates and `tpcds.idx` stay in `benchbox` under its TPC
     licence carve-out and are passed to the library at call time; the MIT
     library ships no TPC query text (decision 8).
   - **TPC distribution decision:** See `docs/tpc-licensing-analysis.md` for
     the owner's recorded distribution decision for
     `BenchBox-dev/benchbox-datagen` (explicitly recorded as a distribution
     decision rather than a legal conclusion). It covers shipping generated
     and TPC-derived source files such as
     `crates/benchbox-datagen-core/src/tpcds_update/columns.rs` and the
     TPC-derived port modules (`tpcds_update/*.rs`, `dsqgen/*.rs`, `qgen.rs`)
     with README attribution and `THIRD_PARTY_LICENSES`, library CI
     sparse-checkout fetching of the pinned BenchBox conformance corpus and
     templates, and enforcing the `THIRD_PARTY_LICENSES` TPC legal notice
     across all eight wheels and the sdist.
2. **Upgrade format conversion to streaming with an explicit row-group policy.**
   Replace full-table `pyarrow.csv.read_csv` + `pa.concat_tables`
   materialization in `benchbox/utils/format_converters/base.py` and
   `parquet_converter.py` with streaming batch conversion and inline row
   counting, and fix the four existing `FormatConversionOrchestrator`
   incompatibilities (`tsbs_devops`, `vector_search`, `coffeeshop`,
   `joinorder_synthetic`).
   - **Row-group size and re-baseline policy:** Streaming conversion cannot
     hold a single SF 10 row group in <= 1,024 MiB RAM. Fix the
     `128 * 1024 * 1024` rows-vs-bytes default bug to an explicit streaming
     target of **122,880 rows per row group** (matching DuckDB's standard row
     group size, recorded in `ConversionOptions` and `data_generation_hash`).
   - **Owner decision (2026-11-24):** Switching from 1 row group per table to
     multi-row-group Parquet shifts Parquet-scan query timings by ~2.5x–6x on
     identical data (historical 1-RG Parquet files understated Parquet-scanning
     engines). The owner signed off on adopting **122,880 rows per row group**
     as the default Parquet layout for all runs immediately, under three
     provenance and corpus controls:
     1. `parquet_writer` and `parquet_row_group_size` are hashed into a
        Parquet-scoped identity (`parquet_data_generation_identity_hash`,
        emitted as `data_generation_hash` on Parquet runs while leaving
        delimited TBL/CSV runs on `base_constants_hash`), preventing silent
        cross-layout comparison between pre-change single-row-group bundles
        and streaming-layout bundles.
     2. Cached pre-streaming Parquet manifests lacking `parquet_writer` /
        `parquet_row_group_size` are treated as stale on Parquet runs and
        regenerated automatically.
     3. Pre-change Parquet corpus baseline inventory audited on
        `origin/published-results` (89 of 496 bundles reference Parquet:
        DataFusion 69, Spark 7, LakeSail 3, BigQuery 3, Databricks 3,
        Snowflake 3, unknown 1). Local Parquet suites (DataFusion, Spark,
        LakeSail) are scheduled for re-baselining once the streaming converter
        lands; existing cloud bundles (BigQuery, Databricks, Snowflake) remain
        marked pre-change without incurring live-cloud spend.
   - **Writer decision (2026-11-25):** PyArrow is the only Parquet writer.
     DuckDB is not a core dependency (it ships only in extras), and the DuckDB
     `COPY` fast path that the streaming converter first added ran out of its
     memory limit on default zstd chunked input and fell back to PyArrow for 6
     of 8 TPC-H tables, so the writer depended on host and input shape. Where
     it did run, its row groups did not match the recorded 122,880 rows, its
     bytes changed between runs, and it wrote NOT NULL columns as nullable.
     PyArrow `open_csv` is configured with `use_threads=False` inside each of
     the two concurrent chunk-file reader threads (avoiding duplicate per-reader
     CSV thread-pool arenas) and writes exact 122,880-row single-chunk groups in
     input order through one `ParquetWriter`, releasing each group and unused
     Arrow pool memory after each write; the output is byte-identical across
     macOS and Linux and to the serial writer. When `validate_row_count` is
     enabled without a pre-supplied `expected_row_count`, a separate thread
     counts each file's non-empty lines while it is parsed; when the manifest
     already supplies `expected_row_count`, the redundant line-count pass is
     skipped.
     Measured on TPC-H from 10-chunk zstd input (`N=3` medians):
     - macOS arm64 (5-minute load 3.79–4.11): SF 1 **3.532 s / 447.3 MiB**
       (max 471.0 MiB, 41.0 MiB headroom under 512 MiB; runs 3.642, 3.524,
       3.532 s; 447.3, 442.9, 471.0 MiB) and SF 10 **37.947 s / 498.1 MiB**
       (max 505.4 MiB, 518.6 MiB headroom under 1,024 MiB; runs 39.255, 37.947,
       37.853 s; 436.8, 505.4, 498.1 MiB).
     - Linux aarch64 glibc 2.39 (4-CPU VM, 5-minute load 0.02–0.65): SF 1
       **3.744 s / 387.0 MiB** (max 388.1 MiB, 123.9 MiB headroom under
       512 MiB; runs 3.947, 3.656, 3.744 s; 388.1, 387.0, 386.4 MiB) and SF 10
       **42.415 s / 431.9 MiB** (max 434.5 MiB, 589.5 MiB headroom under
       1,024 MiB; runs 41.676, 42.415, 44.270 s; 421.1, 434.5, 431.9 MiB).
     - Linux x86_64 on the GitHub-hosted `ubuntu-latest` runner (4 vCPU,
       `.github/workflows/datagen-wheel-budgets.yml`, converter job, default
       dbgen output rather than the 10-chunk zstd input, `N=3`): on AMD EPYC
       9V74 runners, run 46665570298 gave SF 1 **5.955 s** (max 344.0 MiB) and
       SF 10 **60.129 s** (max 349.3 MiB), a 0.13 s wall miss; the single re-run
       the owner approved on 2026-12-01, run 46710849512, gave SF 1 **5.717 s**
       (max 346.7 MiB) and SF 10 **59.520 s** (max 347.8 MiB), within budget.
       On an AMD EPYC 7763 runner, run 46728804272 gave SF 1 7.079 s (max
       332.6 MiB) and SF 10 73.958 s (max 351.6 MiB): wall time on this runner
       class depends on the CPU it is assigned, while memory stays at least
       165 MiB under 512 MiB at SF 1 and 672 MiB under 1,024 MiB at SF 10.
     All 8 table SHA-256 digests match identically between macOS, Linux, and the
     `benchbox-pyarrow-streaming-v2` baseline. On 2026-12-01 the macOS arm64
     and Linux x86_64 digests were identical again at SF 1 and SF 10, and the
     three runs of run 46728804272 (recorded in its `converter.json`) produced
     the same digests. Because both platforms clear the 512 MiB / 1,024 MiB
     ceilings with wide margin and unit tests guard `use_threads=False`,
     conditional line counting, and chunk-boundary byte determinism in PR CI,
     the converter measurement is not scheduled; re-run it by dispatching
     `datagen-wheel-budgets.yml` with `converter` set when reader concurrency,
     block size, or the PyArrow major version changes.
     DataFusion (one partition: SF 10 30.5 s / 476 MiB) and Polars (SF 10
     13.1 s / 2,129 MiB) were evaluated and rejected: each adds a 105–160 MB
     dependency, silently truncates out-of-scale decimals, and would change
     Parquet bytes; Polars also exceeds the memory budget.
3. **Python binding: PyO3 with abi3 wheels; Python owns the manifest.**
   - The library is a PyO3 extension module built as `cp311-abi3` wheels for
     macOS arm64 and x86_64, Linux glibc and musl (x86_64 and aarch64), and
     Windows x86_64 and arm64. All eight wheels and the sdist ship
     `THIRD_PARTY_LICENSES` (licenses and `NOTICE` files of every linked crate
     plus the TPC legal notice covering TPC-derived data and logic), enforced
     in CI and release validation (see `docs/tpc-licensing-analysis.md`). It
     exposes:

     ```text
     (benchmark, scale_factor, seed, table, part, parts, options)
         -> Arrow record batch stream (Arrow PyCapsule interface)
     (benchmark, scale_factor, seed, format, compression, threads, output_dir, options)
         -> generated table files + per-file statistics
     (benchmark, scale_factor) -> per-table row counts and key ranges
     (benchmark, template text, distributions, scale_factor, seed, stream, options)
         -> query text + substituted parameter values
     ```

   - No subprocess and no temporary files: in-memory consumers receive Arrow
     batches through the Arrow C Data Interface.
   - Zero dependency on BenchBox Python code, `PlatformAdapter`,
     `benchbox-sqlglot`, query translation, or runner orchestration. BenchBox
     CI runs schema checks against the locked release, a dedicated job
     against the floor, and a scheduled job against the newest in-range
     release (decision 10); the library
     repository does not depend on BenchBox.
   - `benchbox/utils/datagen_manifest.py` (`DataGenerationManifest`) remains
     the sole writer of `_datagen_manifest.json` and records
     `generator_backend = "benchbox-datagen"` and the library version.
   - Parquet is written in Rust with BenchBox Arrow types (the
     `ArrowTypeMapper` rules: `INTEGER` as `int64`, `Utf8` strings, bare
     `DECIMAL` as `decimal128(15, 2)`), the 122,880-row row-group policy, and
     NOT NULL columns marked non-nullable. Parquet bytes depend only on the
     library release and options, never on thread count. Without release-gated
     cases, identity and parity evidence are keyed by benchmark, scale and
     library release; the scheduled newest-in-range job adds a new release to
     that evidence when it passes (decision 10). The recorded writer
     identity is `benchbox-datagen-<major>`, so library-written Parquet never
     shares a cache or corpus identity with PyArrow-written Parquet.
   - Delimited output stays available for loaders that need it. TPC rows are
     written without the trailing `|`, so no post-processing strip is needed.
     The Python streaming converter (decision 2) stays for legacy-backend data
     and `benchbox convert`.
   - **Plain native Parquet is written once, directly (2026-12-22).** This
     supersedes keeping delimited files for plain native Parquet. The target
     format and codec flow into generation, so `benchbox run --table-format
     parquet[:codec]` and `benchbox datagen --format parquet` call
     `benchbox-datagen` once per format group with `format="parquet"` and write
     no `.tbl`, `.dat` or `.csv` file. This covers `tpch`, `tpcds`, `ssb`,
     `tpch_skew`, `h2odb`, `vector_search`, `coffeeshop`, `clickbench`,
     `joinorder_synthetic`, `amplab`, `tsbs_devops`, the native synthetic
     `nyctaxi` and `flightdata`, and the TPC-H passthrough consumers
     `read_primitives`, `tpchavoc` and `ai_primitives`. `write_primitives`,
     `transaction_primitives` and `datavault` write their staged tables as
     Parquet directly too, but for Delta Lake and Iceberg they still convert
     delimited files. `datavault` writes its Parquet tables with DuckDB `COPY`,
     not the library: one `<table>.parquet` file per table with the requested
     codec and row groups of up to 122,880 rows, recorded as `parquet_writer`
     `duckdb`. `tpcdi`, `tpcds_obt`, `semi_structured`, real `joinorder` data
     and real BTS downloads are unchanged. Real TLC downloads requested as
     Parquet are written as one PyArrow Parquet file per table.
   - **Identity and provenance for direct Parquet.** The manifest records
     `parquet_writer`, `parquet_row_group_size`, the codec as
     `parquet_compression`, and the SHA-256 of every file, all taken from the
     per-file statistics the library reports while it writes; BenchBox never
     reopens or rereads a Parquet file it generated. `data_generation_identity_hash`
     stays the source-level identity shared with delimited output; the writer
     and layout identity live only in `parquet_data_generation_identity_hash`.
     `vector_search` also records `parquet_table_layouts` for byte-capped row
     groups, derived from the reported row and row-group counts.
   - **Codec and refusals.** The Parquet codec is `zstd` by default;
     `--table-format parquet:<codec>` or an explicit `--compression <codec>`
     (`snappy`, `gzip`, `zstd`, `none`) selects another one. Delimited-file
     compression defaults from configuration never change it. Conflicting
     explicit codecs, `bzip2`, `xz`, partition columns, a row-group size other
     than 122,880 without a layout, a data page version, unmerged shards and the
     DuckDB writer requirement are refused before the output directory is
     touched.
   - **Dataset paths.** Delimited text and each table format have their own
     directory, so they never overlap. A run whose format is delimited text
     uses `<benchmark>_sf<scale>`; any other format, named with
     `--table-format` or chosen by the platform default, uses the sibling
     `<benchmark>_sf<scale>__format_<format>`. The rule applies to the default data directory, to `--output`
     folders, to `--datagen-part` sets, to cloud paths passed from Python and
     to the local cache of a CLI cloud output. The CLI's cloud staging target
     is not renamed. Benchmarks that read TPC-H data take it from the source
     directory of the same format. `run_benchmark_lifecycle` binds the native
     writer and picks the directory just before generation, so a format chosen
     after the benchmark object is built is honoured. Both datasets stay on
     disk; the extra space is the user's choice. A folder that is not named
     `<benchmark>_sf<scale>`, such as a Python `output_root="/mnt/data"`, holds
     its format directory inside it. `benchbox compare --data-dir` takes the
     format from a `__format_<format>` folder, reads text from any other folder
     and refuses a layout folder.
   - **Old Parquet folders.** A delimited run in an unsuffixed folder that holds
     only native Parquet removes that folder's manifest before generating, so
     the Parquet files are no longer owned, replaced or deleted; the new
     manifest lists only the delimited files. Parquet in per-table directories
     would collide with the delimited tables, so that run is refused before
     generation.
   - **Parquet is the default where timed queries scan generated files
     (2026-12-31, after release 0.6.1).** `run_benchmark_lifecycle` and the dry
     run choose the format once, before generation: DataFusion SQL, MotherDuck,
     Glue, EMR Serverless, Athena Spark, Dataproc, Dataproc Serverless, Fabric
     Spark, Synapse Spark, external runs that read generated files, and the
     Polars, DataFusion, pandas, Dask, PySpark and LakeSail DataFrame engines
     default to `parquet` (pandas and Dask by the owner's decision of
     2027-01-01). cuDF keeps delimited text. TPC-DI,
     Semi-Structured, Metadata Primitives, an attached external table and a
     file layout that writes another format keep their own format. Join Order
     and TPC-DS OBT already generate Parquet on every engine, so they get no
     default and use one directory everywhere. An explicit
     `--table-format` wins and `text` selects the delimited files. An explicit
     codec becomes the Parquet codec; a compression level is refused.
     Benchmarks without native Parquet go through the shared converter, which
     DataFusion also uses for text left by an earlier run.
     Timings of DataFusion and DataFrame runs are not comparable with earlier
     releases; layout is not part of the ranking key. `benchbox compare` still
     compares a delimited-text run with a Parquet run of the same source data:
     a Parquet result records `data_generation_source_hash`, the source-level
     identity, and when it matches the other run's identity the difference is
     reported as an input-layout difference, not as different data. Two cases
     differ. External-table results keep their external format, so external
     text and external Parquet stay separate in rankings and in compare. A
     TPC-DS OBT run generated as delimited text (`output_format=dat`) records
     no source identity shared with Parquet, so compare reports it against a
     Parquet run as different data.
   - **Speed on pandas and Dask.** pandas loads much faster from Parquet, but
     many TPC-H queries are slower: at SF 1 the geometric mean is about 8%
     slower and ten queries are slower in every run. Dask queries are mostly
     faster.
   - **Not yet covered by the default.** Python code that calls
     `run_with_platform` or `adapter.run_benchmark`, and
     `benchbox compare --run` on DataFrame engines, choose no format and read
     what is already there.
   - **A default format and an existing database.** Only a format the user
     names is checked against the layout recorded in a database. A run without
     `--table-format` reuses the database, whatever it was loaded from, and its
     result records `table_format` only when the recorded layout matches the
     current Parquet data.
   - **Reuse.** A cache is reused only when its recorded format and codec match
     the request, so a warm rerun makes no generator call and a codec change
     regenerates inside the format's directory. A Parquet cache is never reused
     for a run whose format is delimited text, and such a run loads only the
     delimited files of a directory that lists both, such as one written by
     `benchbox convert --output` pointed back at its input. MotherDuck,
     Snowpark Connect and Athena external mode select that Parquet; these are
     the exceptions. An explicit `--table-format text` in external mode is
     refused before generation on a platform that reads no text files there,
     such as Athena, Azure Synapse, Trino, Snowflake or BigQuery, and on
     DataFusion for compressed text or text with a null marker.
   - **Layouts and conversion.** A sorted, partitioned or clustered layout uses
     `__format_<format>_layout`, apart from whole-dataset `--table-format`
     runs. `benchbox convert` without `--output` writes to the folder of the
     target format, lists only that format in its manifest, leaves the input
     unchanged and refuses a folder that already holds a dataset. A
     native benchmark may regenerate its own data over a converted folder, as
     before.
   - `FormatConversionOrchestrator` skips native Parquet that is already
     current and stamps the SHA-256 on the files it does convert.
4. **Backend selection: no `auto` mode, no silent fallback, per-benchmark
   cutover.**
   - `--datagen-backend legacy|native` on `benchbox datagen` and `benchbox run`
     stays, backed by the per-benchmark default table in
     `benchbox/utils/datagen_backend.py`; `native` means `benchbox-datagen`.
     The `tpcgen-cli` entries in that table and the unconditional
     trailing-`|` strip tied to them are replaced when the library backend
     lands; the `tpcgen-cli` subprocess adapter is not merged.
   - Before the first cutover, the library is the optional extra
     `benchbox[native-datagen]`. `--datagen-backend native` fails loudly with
     an actionable message when the extra is missing, the platform has no
     wheel, or the benchmark or scale is not yet implemented.
   - **Status (2026-12-02): first cutover done for `tpch` and `tpcds`.** Their
     defaults in `DEFAULT_DATAGEN_BACKENDS` are `native`.
     `benchbox-datagen==0.1.0` is a required dependency selected by
     environment markers on the eight published wheels (CPython on macOS
     arm64/x86_64, Linux x86_64/aarch64 and Windows AMD64/ARM64; musl and glibc
     share the Linux markers). The `native-datagen` extra is removed. The
     default is the same on the CLI, the MCP tools and unbound `TPCH` and
     `TPCDS` objects, all through `get_default_datagen_backend`. It is decided
     from the platform (`NATIVE_WHEEL_PLATFORMS`, and glibc 2.28 or newer on
     Linux glibc hosts) and the benchmark's scale floor, never from a failed import or generation. The default
     is `legacy` only when one of these holds: the platform has no wheel; the
     host is Linux with glibc older than 2.28; or the run is TPC-DS below scale
     factor 0.01. A request for an option the library cannot honour (TPC-DI
     with data organization) fails with an error naming the option and the
     alternative, unless `--datagen-backend legacy` is explicit; it never
     switches backends silently. Vector Search is native-only and has no legacy
     option: BenchBox 0.5.1 was the last release with the NumPy generator,
     and widths above 65,536 dimensions fail by name until the library lifts
     its cap. Every other
     native benchmark applies data organization directly inside
     `benchbox-datagen` without generating or re-reading intermediate delimited
     files; legacy generators refuse data organization with a named error.
     The library also writes and commits Delta Lake and Iceberg tables from
     the metadata it holds when each file closes, so generation never opens a
     Parquet file it wrote. BenchBox supplies the configuration and records
     the result. A Python conversion step was rejected because it rereads
     whole tables and needs memory in proportion to their size.
     The manifest records the layout and the identity hash covers it. Explicit `native` where the platform has no wheel fails
     loudly. `--official` is not a condition: official runs resolve the same
     default as every other run. Owner decision 2026-12-01: the Linux wall-time-only misses on the
     hosted runners do not block the cutover, because native is faster than
     legacy on the same runner class. Native TPC-H differs from `dbgen` for
     `0.0102 <= SF < 0.0241` (carried supplier patch, `tpcgen-rs` fork commit
     `12a75b68`, upstream pull request 679) and has a separate cache identity
     in that range.
   - **Data-organization request channel:** `benchbox run` passes its data
     organization (from `--presort` or a tuning configuration) to the
     generators through the process variable
     `BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON`. The default backend lookup
     (`native_datagen.data_organization_in_effect`) treats that variable as a
     data-organization request. The run command therefore sets it only for
     the duration of the run and restores the previous value afterwards, on
     success and failure alike. Any new writer must do the same, or later
     runs in the same process see an organization request they did not make.
   - **Native layout contract.** Reject invalid organization requests before
     generating or reusing data. Resolve table and column names without regard
     to case, rejecting ambiguous matches. Database ingestion methods do not
     select file clustering. The default Parquet target is 122,880 rows,
     subject to the writer's wide-row byte cap. Record explicit overrides.
     Preserve the logical Arrow schema, including time-of-day values.
   - For globally ordered output, use ascending partition keys, then the
     spatial key when requested, then the specified sort columns in their
     respective directions. Use source position as the final tie breaker,
     independent of worker scheduling. Place nulls last; NaNs follow finite
     values in either direction and precede nulls. Spatial keys accept
     integers, booleans, decimals, dates, timestamps, and strings (8-byte
     prefix), with 1-16 columns for Z-order and 2-16 columns for Hilbert, and
     place nulls last via an explicit flag; reject unsupported dimensions and
     types before writing.
     Independent `--datagen-part` slices cannot promise global order.
   - A tuning partition key is an order prefix, not permission to create
     directories. Only an explicit physical partition request selects Hive
     directories for Parquet or the table format's native partition spec.
     For nonempty Hive output with a target of N files, split each partition
     at `ceil(total table rows / N)` rows and record the actual file count
     and logical order. Never merge distinct partitions to meet the target.
     File names, lengths and bytes must be stable for native Parquet at a
     fixed layout and writer contract across worker counts and batch sizes.
     Repair may recompute ordering, but matching files keep their timestamps.
     Transaction logs are not byte-reproducible output.
   - **Organized Parquet publication.** Write organized files to a staging
     directory inside the dataset, then publish under the dataset lock with the
     manifest last. A target file that already has the expected SHA-256 stays in
     place, a file listed in the previous manifest may be replaced, and any
     other file in a table directory stops publication before a change. The
     same rule resumes an interrupted publication, because generation is
     deterministic. Before reusing local organized Parquet data, check the
     recorded layout and each file's size. A missing or resized file triggers
     repair. Repair checks digests to identify which tables to regenerate.
   - **Content verification.** Routine reuse does not read data files to
     detect changes that preserve their size. Dataset reuse also ignores
     modification times; only the DataFrame cache uses them. A manifest that
     lacks a table the benchmark needs is not reused. To compare file contents
     without modifying the dataset, run
     `benchbox datagen --verify-digests DIRECTORY`. It checks generated files
     against their manifest digests, converted folders against their
     conversion receipts and TPC-DI data against its staging manifest. Use
     `--verify-parts` to check and finalize a part set before its first load.
   - **Organized Delta and Iceberg repair.** The manifest records the table
     version and each live file's size and SHA-256 as the writer computed them.
     Reuse checks live data file sizes and the digest of the Delta log or
     Iceberg metadata. Iceberg's recorded location must also match the current
     directory, or a copied table would read the original's files. Repair
     writes the damaged table to a fresh directory and leaves healthy tables
     alone. A layout change also creates new directories.
     After publishing the manifest and at the start of a run, BenchBox removes
     a superseded directory only if the current manifest no longer names it,
     no reader holds a lease on it and the complete folder matches its
     inventory in `_datagen_superseded_tables.json`. Without a readable manifest
     or proof of ownership, BenchBox keeps the directory.
   - **Hive readers.** Partition columns exist only in directory names, so a
     loader must supply their declared types and column order. DuckDB, Polars
     and pandas do this. Other platforms refuse the files instead of loading a
     table without its keys. Physical partitioning stops at `max_partitions`
     (1,024 by default), which is not part of the dataset identity.
   - **SF 10 parity (2026-12-02):** the SHA-256 of every delimited table
     (8 TPC-H tables, 24 TPC-DS tables, `dbgen_version` excluded) from the
     native backend equals the bundled `dbgen` and `dsdgen` output at SF 10, so
     10 joins the byte-identical scales for `benchbox-datagen` 0.1.0 and the CI
     parity scale lists.
   - **SSB cutover:** `ssb` resolves the same `get_default_datagen_backend`
     default as `tpch` and `tpcds`, with the same legacy conditions (no wheel,
     old glibc, data organization, compression), on the CLI, the MCP tools,
     unbound `SSB` objects and `--official` runs. `--datagen-backend legacy`
     stays selectable. A native SSB run validates query row counts against the
     native references (`ssb_native_row_counts_sf*.json`, regenerated from
     `benchbox-datagen` 0.1.0 data at SF 0.01, 0.1, 1 and 10); a legacy run
     validates against the legacy references. Published SSB results are
     re-baselined once after the switch.
   - A benchmark's default moves to `native` only after it passes every gate
     below. At the first cutover `benchbox-datagen` becomes a required
     dependency on every platform with a wheel (environment markers), so the
     default never depends on which extras are installed. Every supported
     platform has a wheel, so no platform table is needed; a platform counts
     as native only when both data and query generation pass there.
   - The TPC-H and TPC-DS benchmark classes load their query managers lazily:
     data-only consumers (`benchbox datagen`, `ai_primitives`, derived data
     paths) never require a query generator.
   - **Derived TPC consumers (2026-12-02): on the native default.**
     `tpchavoc`, `read_primitives`, `write_primitives`,
     `transaction_primitives`, `datavault` and `ai_primitives` resolve the
     TPC-H default, through the same `get_default_datagen_backend` with the
     same legacy conditions. `tpcds_obt` is no longer a derived consumer of
     TPC-DS data: decision 9 replaces its TPC-DS default.
     `--datagen-backend legacy|native` is accepted for them on the CLI, and an
     explicit `legacy` binding (`bind_datagen_backend`) reaches every nested
     generator, so a run never reports `legacy` while writing native data. Their
     query parameters follow the resolved backend: `tpchavoc` through
     `qgen_for_backend`, `tpcds_obt` and the TPC-DS DataFrame parameter
     adapters through `dsqgen_for_backend`, and `datavault`'s TPC-H-style
     parameters come from the library `qgen` with the run seed (its query text
     is unchanged). `tpch_skew` stays on `legacy`: its base data and skew pass
     are the legacy path until the library implements it, and explicit
     `--datagen-backend native` is rejected for it. A derived run records the
     data generator of the manifest it used (decision 5). The
     `native-datagen-parity` job covers each consumer on the shipped default
     with a data-identity and query-parity test per consumer.
   - **Unsupported options on `native`:** Options not implemented by
     `benchbox-datagen` are rejected on `native` with an actionable error and
     remain supported on explicit `--datagen-backend legacy` with no automatic
     backend switch, except Vector Search. Vector Search is native-only (the
     NumPy generator was removed after BenchBox 0.5.1), so dimensions above
     65,536 fail by name on every request until the library lifts its cap.
   - **Official TPC-H and TPC-DS runs (`--official`):** Official runs use
     `benchbox-datagen` like every run. `--official` does not change backend
     selection, an explicit `--datagen-backend native` with `--official` is
     accepted, and explicit `--datagen-backend legacy` keeps working while the
     bundled C tools ship. Owner decision 2026-12-02, superseding the earlier
     guard that rejected `--official` runs on `native` and kept native
     provenance out of results recorded under `compliance_class='official'`.
     The evidence is byte identity with `dbgen` and `dsdgen` at the verified
     scales and the query conformance corpus (decision 8). `official` is
     BenchBox's run class, not a claim of a TPC audit or certification. Result
     bundles record the data generator (`benchmark.data_generator_backend`,
     `benchmark.data_generator_backend_version`) and, for native query
     generation, the query generator (`config.query_generator` with backend,
     name and version). A run on `native` is recorded, ranked and published
     exactly like the same run on `legacy`: native data or query generation
     lowers no compliance class and holds no result. After C toolchain
     retirement (decision 7) nothing changes for official runs.
   - `--datagen-backend legacy` remains available until the selected
     benchmark's legacy generator is retired under decision 7.
5. **Per-benchmark versioning, folder identity, and Parquet layout provenance.**
   - **Never bump global `DATA_GENERATION_VERSION`** in
     `benchbox/utils/datagen_version.py` for individual generator changes,
     because it feeds `compute_base_constants_hash()` for every benchmark and
     would invalidate all cached datasets. Use a per-benchmark generator
     version registry instead.
   - Record `generator_backend` and `generator_backend_version` in
     `_datagen_manifest.json` for audit provenance. A derived consumer that
     shares a source directory records the generator named by the source
     manifest it read, never the backend it is bound to. A consumer bound to
     `legacy` that finds a native `tpch` or `tpcds` directory at a verified
     byte-identical scale reuses it and records `benchbox-datagen`, because
     the bytes are the same and the manifest states what wrote them. Outside
     those scales the native directory has a different identity, so a legacy
     binding regenerates under `legacy`.
   - In `compute_datagen_identity_hash()`:
     - For **byte-identical delimited TPC output** (`tpch` and `tpcds` at every
       verified scale), hash content/schema identity rather than the backend
       name so `dbgen`/`dsdgen` and `benchbox-datagen` delimited datasets share
       `datagen/<benchmark>_<sf>` and retain comparable corpus hashes. Sharing
       is limited to the scales verified byte-identical. Without release-gated
       cases, identity and parity evidence are keyed by benchmark, scale and
       library release; the scheduled newest-in-range job adds a new release to
       that evidence when it passes (decision 10). Native TPC-H at `0.0102 <= SF < 0.0241` is not byte-identical
       (see the carried-patch table), so it gets a backend-specific identity
       hash and its own directory.
     - For **non-identical outputs** (any Parquet writer/row-group change,
       library-written Parquet, or any rewritten SSB or synthetic generator),
       include per-benchmark generator version, Parquet writer/row-group
       layout, and backend in `compute_datagen_identity_hash()`, enforce
       exact match in `manifest_datagen_is_current()`, and isolate validation
       runs in private directories. For native output with release-gated cases,
       decision 10 replaces the installed library version in this match with
       the output contract; otherwise the release stays in the match, extended
       by the scheduled job as decision 10 describes.
6. **Deterministic generation for SSB and the synthetic generators.**
   - Each generator uses a fixed-block per-table RNG (`rand_chacha` pinned,
     owned sampling code, integer or pure-Rust `libm` math) so output is
     bit-exact across thread counts and platforms.
   - Output may differ from the legacy Python generators. Each rewrite bumps
     that benchmark's generator version, passes the acceptance gate below,
     and freezes golden per-table SHA-256 hashes and expected row counts.
   - `ssb` replaces `random.Random(42)` and `SSB_EXPECTED_ROW_COUNTS` under
     the same rules, after the SSB row-count references
     (`crr-c2-row-count-references-tpc-and-ssb`) land. It does not wait for
     the Polars SSB publication work (owner decision 2026-12-01): published
     SSB results are re-baselined once after the switch. It
     requires exact DuckDB and DataFusion agreement across all
     13 SSB queries at SF 0.01, 0.1, 1.0 and 10.0. Its table row counts
     follow the SSB specification (`part` is 200,000 x floor(1 + log2 SF),
     `date` has 2,556 rows), not the legacy generator.
   - `tpch_skew` exposes an arbitrary scale-factor interface without an SF 100
     cap, uses a constant-memory sampler, preserves the legacy floating-point
     rank-to-key projection, applies only a narrow supplier-bridge repair, and
     rejects linked-table requests that cannot produce four distinct suppliers.
     Every preset and custom `tpch_skew` configuration generates on `native`:
     BenchBox passes the complete skew configuration and its seed to the
     library and records them as `native_options` and `native_seed`.
7. **Retire the generators after validation, and keep everything the library reads.**
   Keep existing generators available during the library buildout. Retire
   each group when its own requirements are met:
   - the C tools `dbgen`, `dsdgen`, `qgen` and `dsqgen`, the compile scripts
     and Dockerfiles, the binary identity workflow, the patch stack and the
     binaries under `benchbox/_binaries/`, after the native replacements
     preserve supported operations, qualification and published query replay
     pass without the C tools, and refresh parity is recorded. Keep Windows
     ARM64 and every verified working scale. Sorting, partitioning, clustering,
     and compression remain supported. A tested error may name the last
     compatible BenchBox release on a runtime with no supported native wheel,
     or for TPC-DS below SF 0.01 only if bounded probes on both generators find
     no working case. Losing a supported runtime or a verified working scale
     blocks retirement;
   - DIGen and Java discovery for TPC-DI (removed before BenchBox 0.6.0, never in a published release;
     the explicit `legacy` backend is refused for TPC-DI);
   - the legacy Python generators for SSB, the eight synthetic benchmarks,
     nyctaxi and flightdata, including the skew path's `dbgen` base, after
     their native replacements preserve supported options, pass validation,
     and the affected published results are rebaselined. Keep any legacy
     generator needed to reproduce a result within the supported window
     until the owner decides.

   Neither the bundled TPC tools nor the legacy Python generators need a
   minor release after cutover before retirement.

   These stay, because native query generation and TPC-DI read them: the
   TPC-H and TPC-DS query templates (`benchbox/_binaries/tpc-h/templates`,
   `benchbox/_binaries/tpc-ds/templates`), `dists.dss`, `tpcds.idx`, the TPC-DI
   appendix SQL, and the TPC licence texts with their SHA-256
   manifest entries. The template lookup moves out of `tpc_compilation.py`
   (`get_tpc_templates_dir`, imported by `benchbox/core/tpch/native_qgen.py`,
   `benchbox/core/tpch/queries.py`, `benchbox/core/tpcds/c_tools.py` and
   `benchbox/core/dataframe/memory_model.py`) into a module that does not
   depend on the compiler before that file is deleted.

   Direct callers of the C tools that retirement migrates or deletes:
   `benchbox/core/tpcds/qualification/runner.py` (`dsqgen` and `dsdgen`, to
   the library), `benchbox/core/tpcds/parameter_extractor.py`,
   `benchbox/core/tpcds/dataframe_queries/parameter_adapters.py`,
   `benchbox/core/tpch/parameter_extractor.py`,
   `benchbox/core/tpcds/c_tools.py` and `benchbox/core/tpch/queries.py`
   (`DSQGenBinary` and `QGenBinary`, kept only behind the legacy selectors
   `dsqgen_for_backend` and `qgen_for_backend`), `benchbox/core/tpchavoc/equivalence.py`
   and `benchbox/core/tpch_skew/generator.py` (unbound `TPCHDataGenerator`),
   and the data generators of `tpchavoc`, `read_primitives`,
   `write_primitives`, `transaction_primitives`, `datavault` and
   `ai_primitives`, which reach `dbgen` only through an explicit `legacy`
   binding (`tpcds_obt` has no legacy path after decision 9). Historical results stay reproducible by installing an
   older BenchBox. Before removal the TPC-DS qualification runner generates
   data through the library, TPC-DS refresh sets come from the library
   (done), and every published bundle's recorded query parameters replay
   through the library.
8. **Query generation in Rust, with the C tools as the oracle until retirement.**
   - The library implements TPC-H `qgen` (substitution parameters, `-d`
     default parameters, update-stream numbering) and TPC-DS `dsqgen` (the
     template language, `tpcds.idx` distributions, `rowcount()` scaling and
     the three draw shapes BenchBox uses: one template, one template with
     `-STREAMS`, and all templates per stream). Templates and distributions
     come from BenchBox at call time.
   - Parameter values are the contract; cleaned query text (after
     `_clean_sql` for TPC-H and newline normalisation for TPC-DS) is the
     regression check. Seeds, stream numbering and stream order match the C
     tools exactly, including BenchBox's patched fractional TPC-DS scaling.
   - The oracle is the bundled linux-x86_64 `qgen` 3.0.0 and `dsqgen` 4.0.0
     with BenchBox's patched templates, named by SHA-256 in a frozen
     conformance corpus that CI replays without any C binary. Where the
     oracle does not terminate (`qgen` seed 0 for Q7 and Q12) the library
     raises an error; a case the oracle answers differently across runs is
     excluded from the gate only with that evidence recorded in the corpus
     manifest, and the library is deterministic for it.
   - Consequence: BenchBox no longer runs the TPC-supplied QGen and `dsqgen`
     (TPC-H clause 2.1.4.1, TPC-DS clauses 4.1.2 and 4.3.1), so its TPC runs
     are TPC-derived, not specification-compliant executions. The corpus
     proves equivalence with the official tools for every seed, stream and
     scale it covers; documentation says so. Consistent with decision 4,
     `--official` TPC runs use `native` like every run, and results record the
     generator that produced the data and the queries.
   - The library pins upstream `tpcdsgen` to `CompatMode::C` distributions so
     data and query parameter domains come from the same lineage as
     `tpcds.idx`.

9. **`tpcds_obt` is generated natively by `benchbox-datagen`.**
   - The library generates the `tpcds_sales_returns_obt` table (715 columns in
     `full` mode, 424 in `minimal`) in Parquet and delimited form, with the same
     columns, types, dimension modes and channel subsets as the BenchBox build
     it replaces. Each OBT row is computed from the TPC-DS generation
     algorithms: a sales line, its return paired by merging the sales and
     returns generators over the same source-row range, and dimension attributes
     looked up by surrogate key in dimension tables that the library generates
     once in memory in the same run. No generated file is read back and no
     database or join engine is used.
   - BenchBox keeps no join-based OBT build. The DuckDB build in
     `benchbox/core/tpcds_obt/etl/transformer.py` and its scratch and spill
     handling are deleted, `tpcds_obt` generates no TPC-DS tables, and an
     explicit `tpcds_source_dir` is rejected with a migration error. The
     generator can split the output into multiple files in generation order.
     A run that cannot use the library (no compatible wheel, delimited
     compression, sorting, partitioning, clustering, a scale below the
     TPC-DS minimum or an explicit `legacy` backend) fails with an actionable
     error instead of falling back.
     Historical OBT results stay reproducible by installing the last BenchBox
     release that has the build.
   - The specification is `crates/benchbox-datagen-core/src/tpcds_obt/spec.json`
     in the library, tested against a column and type snapshot of `schema.py`
     taken at a recorded BenchBox commit; BenchBox tests its own column and type
     list against the library output. The generator does not change the output of
     any existing TPC-DS table.
   - The data generation hash of an OBT comes from content inputs only: scale
     factor, dimension mode, channels, output format, the OBT schema version and,
     where the library version's output is not verified identical, that version.
     It does not include the library version otherwise, so a verified library
     upgrade reuses the cache. Where the library has release-gated cases,
     decision 10 replaces that version input with the output contract;
     otherwise the release stays in the evidence, which the scheduled
     newest-in-range job extends when it passes.
   - Published OBT bundles are re-baselined once, after the native switch; cloud
     OBT bundles stay, marked as produced before the change.

10. **Key output compatibility on library output contracts and a range pin, not on the package version.**
   - **Problem.** Until now BenchBox treated the installed `benchbox-datagen`
     version as the test of whether data, references and cached datasets were
     still valid. The version says that something changed, not what changed,
     and it ties every library release to a wide BenchBox edit:
     - Every version bump touched about 11 files that name the version
       (verified-scale allow-lists, verified query-generator versions, the
       TPC-DI verified versions, the exact pin, the source references and
       others) plus the stamped reference files.
     - Pinning 0.4.4 turned `develop` red because the TPC-DS OBT query hash
       changed, while the row counts were identical. The version told BenchBox
       that something differed, not that only one hash had.
     - Regenerating the SF 1 references to re-stamp them exceeds the 6-hour
       limit of a hosted job, so a version bump cannot be verified on hosted
       runners at all.
   - **Decision.** BenchBox keys reference and cache validity on per-benchmark
     output contracts that the library exports, not on the installed package
     version.
     - A contract is an additive case manifest: for one benchmark, a mapping
       from each golden case to the digest of that case's output. Adding a
       golden case to the library leaves every existing case valid. BenchBox
       checks only the cases it relies on; cases it does not use cannot
       invalidate anything.
     - The library exports a contract through
       `output_contract_manifest(benchmark)`, which returns the case-to-digest
       manifest. `output_contract()` is display-only and is never compared.
       `released_output_contracts()` returns the manifests of earlier releases.
     - Patch releases of 0.x never change or remove a case digest. An output
       change ships as a minor release, which BenchBox adopts deliberately: it
       moves the range, regenerates the affected references and records the new
       cases. Patch releases need no hand edit to BenchBox.
     - The dependency is `benchbox-datagen>=0.4.6,<0.5`, replacing the exact
       `==0.4.4` pin; 0.4.6 is the floor because part sets rely on its
       `write_tables(parts=, part=)`, `part_ranges` and `parts/<n>/<sf>` cases. Relying on a case that a later release added (0.4.N)
       requires raising the floor to `>=0.4.N`, so a resolver can never pick a
       release that lacks a relied-on case.
     - The package version stays as provenance only. It is still recorded in
       manifests and bundles, still identifies a defective binary, and still
       identifies the release a historical replay was run against. It no longer
       decides whether output is compatible.
   - **Library conditions.** The decision holds only while the library
     publishes under these rules:
     - **Guard.** The publish job compares the candidate wheel's exported
       manifest with the previous release of the same minor's exported manifest (or the
       manifest committed at that release's tag), without recomputing either
       one. Released manifests are append-only: a patch release may add cases
       and may not rename, remove or change one. The guard is a required step
       of the publish job, not only of pull-request CI.
     - **Cutover precondition.** The floor is the first library release that
       meets the guard, append-only and publish-gate conditions. The range pin
       and the registry field ship in one BenchBox release, so no 0.4.5 or
       later bundle is ever version-only. 0.4.5 must meet these conditions; if
       it does not, the cutover waits for a release that does and the floor
       moves to it.
     - **Release-gated coverage.** A scale or format counts as verified only
       when the library has release-gated cases for it, checked against real
       output before publishing. The publish job runs the TPC-DI goldens at
       scale factors 3, 5, 10 and 100 before it publishes.
     - **Part sets.** `benchbox datagen --datagen-part` writes selected parts of a
       native dataset and a per-part stamp, `_datagen_manifest.part-<k>-of-<n>.json`,
       that records the output-contract entries, library version, benchmark,
       scale, seed, options, any compression, `n`, one logical part, its driver
       ranges, and each file's name, rows, bytes and SHA-256. Worker assignments are not part of
       dataset identity. An identical retry preserves healthy files and repairs
       only damaged or missing output. Verification checks ownership against
       the actual partition plan even outside the examples pinned
       by the library's `parts/<n>/<sf>` cases, which a stamp records and
       `--verify-parts` compares with the installed library. Part outputs are
       never a cached dataset: only `--verify-parts`, after checking that parts
       `1..n` are present, stamps agree, per-table row sums equal the library's
       row counts and the boundary case matches, writes the full manifest, and
       the load path refuses a directory whose stamps have no matching verified
       manifest.
     - **Delta and Iceberg part sets.** Workers stage Parquet files and receipts
       and never commit. `--verify-parts` is the only finalizer: it verifies the
       stamps and digests, records the intended version and files for each table
       in `_datagen_table_commits.json`, commits through the library, and writes
       the manifest last. Recording the intent first lets a retry repeat the same
       request instead of creating another version. A repair replaces only the
       changed file ordinals. The commit reads no data files; the digest check
       before it does. Atomicity is per table, on a local or shared POSIX
       filesystem, with no catalog. Tables record absolute locations, so a
       published set cannot be moved. Nothing removes replaced files or old
       snapshots, because earlier versions still need them.
   - **BenchBox registry.** BenchBox keeps a checked-in registry that maps each
     benchmark and purpose (reference, cache freshness, verified scale, query
     generation, corpus and integrity) to exact library case names and
     digests. The registry, not the installed manifest, is the source of the
     expected digests and of the set of cases a check relies on, so a case
     added by a later patch cannot enlarge the set unnoticed.
     - The registry is append-only by generation: generation, then benchmark,
       then purpose, then a map of case to digest. Runtime checks use the
       current generation. Corpus and integrity checks accept a bundle whose
       recorded entries equal any one generation's entries for that purpose.
     - A test requires that every verified scale and every reference maps to at
       least one case, and that every entry of the current generation exists in
       the installed manifest with the same digest. A CI job installs
       `benchbox-datagen==<floor>` and runs this test, so the floor itself is
       checked. The floor job also runs the parity and structure gates and
       records evidence for the floor release.
     - Stamps and published bundles record the registry entries they relied on
       in a new field (case name and digest). A cache or checked-in reference
       whose entries differ from the current generation is stale. A published
       bundle is never stale: it is judged against every generation.
     - Corpus and integrity checks compare the digests a bundle records with
       the registry, never with the installed library, so a host that has no
       wheel or a newer wheel judges a bundle the same way.
     - Without release-gated cases, identity and parity evidence are keyed by
       benchmark, scale and library release. The scheduled newest-in-range job
       adds the new release to that evidence when it passes. A failure is
       reported to the library as a patch-rule breach. BenchBox either caps the
       range below 0.4.N (`<0.4.N`) until a fixed release, or adopts the
       changed output deliberately, as for a minor release. `!=` is only for a
       one-off defective release. No existing coverage is dropped by this
       decision.
     - Uncovered-scale identity is keyed on an evidence class that the first
       passing job assigns once and never recomputes. A stamp or bundle records
       whether its release had evidence at production time, and its identity is
       never recomputed with later evidence. A BenchBox release uses only the
       evidence it ships with; a newer in-range release runs uncovered scales
       unverified, with a named reason.
     - A release whose generator source is unchanged from an evidenced release may inherit that release's uncovered-scale evidence under the named class "unchanged generator source". Each row is recorded per release, names its proof (the source diff between the two releases and the publish guard result), and is never inferred at run time.
   - **Scope.** Each version-keyed site in `benchbox`, `scripts`,
     `_project/scripts` and `.github` is classified below.

     | Site | Today | After |
     | :--- | :--- | :--- |
     | `pyproject.toml` dependency pin | `==0.4.4` | Contract: `>=0.4.5,<0.5`, floor raised when a relied-on case is added |
     | Cache and manifest freshness: `manifest_datagen_is_current()`, `manifest_backend_is_current()`, `compute_datagen_identity_hash()` in `benchbox/utils/datagen_version.py`, and their callers in the generators and `native_organization` | Recorded `generator_backend_version` must equal the installed version | Contract: registry cases for the benchmark's freshness purpose; a mismatch with the installed library is stale |
     | `VERIFIED_BYTE_IDENTICAL_BACKENDS` and `VERIFIED_OBT_OUTPUT_SCALES` | Keyed by version string | Contract where the library has release-gated cases for the scale or format; otherwise parity evidence keyed by benchmark, scale and library release, extended by the scheduled job |
     | Native Parquet conversion check in `benchbox/core/runner/conversion.py` | Recorded version must equal installed version | Contract: the delimited data's relied-on cases must match the installed library; a mismatch is stale and asks for regeneration |
     | Run qualification check in `benchbox/core/runner/qualification.py` | Manifest version must match the run's generator | Contract: same case check as freshness; the written version is still reported |
     | Row-count references in `reference_row_counts/*.json` and `row_count_references.py` | Stamp holds `generator_backend_version`, `native_generator_version` and a version-derived `data_stamp` | Contract: stamp records registry cases; see migration |
     | Query-generation stamp in `benchbox/core/expected_results/query_generation.py` | `native_generator_version` hashed into `query_generation_hash` | Contract: registry query-generation cases |
     | `VERIFIED_QUERY_GENERATOR_VERSIONS` in `benchbox/utils/datagen_version.py` (the check in `stream_checks.py:39` imports it) | Allow-list of versions | Contract: registry query-generation cases verified against the conformance corpus |
     | `VERIFIED_QUERY_GENERATOR_VERSIONS` in `benchbox/core/results/corpus_rule.py:124`, used at `:1596-1600` | Bundle from an unlisted version is held as unranked | Corpus: bundle records registry digests, judged against every registry generation; a version-only bundle gets the verdict of the frozen table |
     | OBT version match in `benchbox/core/validation/stream_checks.py:325-327` | Exact `native_generator_version` match | Contract: registry OBT query cases |
     | `TPCDI_VERIFIED_NATIVE_VERSIONS` in `corpus_rule.py:150`, used at `:919` and `:990` | Allow-list of versions for submitted bundles | Corpus: bundle records registry digests, judged against every registry generation; a version-only bundle gets the verdict of the frozen table |
     | TPC-DI staging reuse in `benchbox/core/tpcdi/sources/staging.py` `generate` | Manifest `library_version` must equal installed version | Contract: the `digen/{sf}/*` cases |
     | `verify_staging` in `staging.py` | Manifest `library_version` equals the staged source's version | Version: provenance self-consistency |
     | `benchbox/core/tpcdi/sources/downsample.py:719` and `:737` | Source library version recorded and compared | Version, on purpose: downsample reuse stays keyed on the version because downsampling is cheap and the version is its provenance; the downsampled scales stay pinned by BenchBox's own `source_data_sha256` |
     | `VERIFIED_NATIVE_VECTOR_VERSIONS` in `integrity_validator.py` (`:359`, `:382`, reached from `:420` and `:515`) | Allow-list of versions | Corpus: bundle records registry digests, judged against every registry generation; a version-only bundle gets the verdict of the frozen table |
     | Vector `data_generation_hash` recomputation in `integrity_validator.py:310-318` and `_BASE_ERA_NATIVE_VERSIONS` (`:323`) | Identity hash including the version, versions 0.1.0 to 0.4.3 | Version: the v1 identity function, with the verdict from the frozen `_BASE_ERA_NATIVE_VERSIONS` table |
     | Vector Search sizing message in `benchbox/core/vector_search/generator.py` | Names 0.4.4 | Contract: the range pin replaces the named version; the message states the range |
     | `generator_backend_version` recorded in manifests and bundles (`generator_base.py`, `schema.py`, `models.py`, `loader.py`, `tpcdi_audit.py`) | Recorded value | Version: provenance, unchanged |
     | Other bundle checks on `data_generator_backend_version` in `integrity_validator.py` and `corpus_rule.py` (defective-binary identification) | Version equality | Version: defective-binary identification, unchanged |
     | `generator_version` and qualification records in `library_synthetic.py`, `tpch/qualification.py`, `tpcds/qualification/library.py` | Recorded installed version | Version: provenance, unchanged |
     | `_project/scripts/replay_tpcds_obt_row_counts.py` (replay of 0.4.0) | Requires 0.4.0 | Version: the replay runs in a separate environment with the 0.4.0 wheel, since the project range excludes it |
     | `_project/scripts/measure_datagen_organized.py`, `resolve_datagen_budget_wheel.py` and the `uv.lock` wheel check | Exact released wheel | Version: a performance measurement is of one wheel |
     | CI parity trigger on a change to the `benchbox-datagen` entry in `pyproject.toml` or `uv.lock` (`.github/workflows/ci.yml`) | Runs parity when the pin changes | Kept for lock changes, plus a scheduled job (see the gates) |

   - **Migration of existing references and bundles.**
     - BenchBox keeps today's identity recipe as a named v1 function. It
       serves every stamp or bundle that has no case digests, so those still
       validate and no cache key silently changes.
     - BenchBox freezes, verbatim and per purpose, today's verdict tables:
       `VERIFIED_QUERY_GENERATOR_VERSIONS` (both copies),
       `TPCDI_VERIFIED_NATIVE_VERSIONS`, `VERIFIED_NATIVE_VECTOR_VERSIONS`,
       `VERIFIED_BYTE_IDENTICAL_BACKENDS`, `VERIFIED_OBT_OUTPUT_SCALES` and
       `_BASE_ERA_NATIVE_VERSIONS`. A version-only stamp or bundle gets
       exactly the verdict those tables give today, never a verdict from the
       installed library. The released manifests are a cross-check only and
       never grant a verdict. The frozen tables are never extended; new
       releases are covered by registry digests.
     - `ssb`, `h2odb`, `clickbench`, `coffeeshop`, `amplab`, `tpch_skew` and
       `joinorder_synthetic` are covered only at SF 0.01 and 0.1, and
       `tsbs_devops` at SF 0.01 and 0.2. Larger cached data for these
       benchmarks therefore regenerates on each library release, by design.
     - The frozen tables cover 0.1.0 through 0.4.4 only. Evidence for later
       releases at uncovered scales is a separate, release-keyed table that
       only the scheduled job and the floor job extend.
     - Version-keyed references that cannot be validated by contract are
       regenerated at cutover: the SSB references stamped 0.1.0
       (`ssb_native_row_counts_sf{0.01,0.1,1,10}.json`), the TPC-DS OBT
       references with their `data_stamp` (a stored identity hash that embeds
       the version at SF 0.1) and `native_generator_version` stamps, and the
       query-generation hashes that fold in the version. Released manifests
       carry no query cases for v0.4.0 to v0.4.4, so those stamps could not
       be validated from a manifest in any case.
     - New stamps record the registry cases they relied on. A reference is
       re-stamped only when a relied-on case changes, not when the version
       changes.
     - Published bundles keep their recorded version. No published bundle is
       re-baselined by this decision.
   - **Error classes.**
     - The installed library disagrees with the BenchBox registry (a missing
       case or a different digest): explicit error naming the benchmark, the
       case, the expected and found digests and the installed version.
     - Cached or generated data does not match the installed library: the
       cache is stale and is regenerated (or the user is asked to pass
       `--force`), as a version mismatch is today. It is not an error.
     - The library is absent: runs raise the backend-unavailable error from
       decision 4. Validation of stamps and bundles uses the frozen tables and
       the registry and needs no wheel.
     - The contract API is missing (a release without
       `output_contract_manifest`): treated as an unknown contract, with the
       same explicit error.
     - An unknown contract is rejected. A version-only stamp or bundle gets its
       frozen table's verdict; a cache whose version is not in that table is
       stale.
     - Offline runs are unaffected: the contracts ship inside the wheel.
   - **Rejected options.**
     - *A bump-only script that edits every version-naming file.* It removes
       the manual edits but keeps the version as the test, so each release still
       invalidates every stamped reference, and a release that changes nothing
       BenchBox uses still forces a regeneration that cannot finish on a hosted
       runner.
     - *An exact pin plus contracts.* With append-only released manifests
       enforced by the publish job, the exact pin adds no output protection for
       the cases a contract covers and keeps the per-release edit. It would
       still guard scales and formats the contract does not yet cover, which is
       why BenchBox keeps its own parity evidence for them until the library
       gates them.
     - *Stamping references from the installed library at run time.* The
       reference would then describe whatever library happens to be installed,
       so a reference could no longer detect an output change: it would be
       rewritten to agree with it.

## Performance Budgets and Validation Gates

### Per-Benchmark Target Budgets (`N=3` Quiet-Host Medians, macOS arm64 / Linux x86_64)

| Subsystem / Benchmark | SF 1 Wall Budget | SF 10 Wall Budget | SF 1 Peak RSS | SF 10 Peak RSS | Basis & Margin |
| :--- | ---: | ---: | ---: | ---: | :--- |
| Streaming `ParquetConverter` (all 11 benchmarks, incl. the 4 currently failing) | <= 6 s (successful baselines) / <= 10 s (repaired 4) | <= 60 s / <= 100 s | <= 512 MiB | <= 1,024 MiB | SF 1 successful baselines 1.45–5.56 s at 695–2,184 MiB RSS; streaming 122,880-row RGs bounds RAM O(1). |
| `tpch` (`benchbox-datagen` delimited / Parquet) | macOS arm64 <= 3 s / <= 4 s; Linux x86_64 (4-CPU hosted) <= 5 s / <= 5 s | macOS arm64 <= 30 s / <= 40 s; Linux x86_64 (4-CPU hosted) <= 60 s / <= 40 s | <= 1,536 MiB | <= 2,048 MiB | Upstream `tpcgen-cli` SF 1 measured 1.34 s / 2.52 s (932 / 616 MiB on 10 CPUs); Parquet budget assumes no CSV round trip. |
| `tpcds` (`benchbox-datagen` delimited / Parquet) | macOS arm64 <= 3 s / <= 4 s; Linux x86_64 (4-CPU hosted) <= 5 s / <= 5 s | macOS arm64 <= 30 s / <= 40 s; Linux x86_64 (4-CPU hosted) <= 60 s / <= 40 s | <= 1,024 MiB | <= 2,048 MiB | Upstream `tpcgen-cli` SF 1 measured 0.91 s / 1.05 s (156 / 586 MiB on 10 CPUs). Linux delimited budgets are 1.25x the worst accepted hosted runs (TPC-DS SF 1 3.12 s; TPC-H and TPC-DS SF 10 46.8 s and 48.0 s; runs 49545661371 and 49617115481); Parquet held at 2.9 s / 25.8 s observed. |
| `ssb`, `h2odb`, `tsbs_devops`, `clickbench`, `vector_search`, `coffeeshop` (delimited / Parquet) | <= 5 s / <= 6 s; `vector_search` on Linux x86_64 (4-CPU hosted) <= 10 s / <= 8 s | <= 50 s / <= 60 s; `vector_search` on Linux x86_64 (4-CPU hosted) <= 95 s / <= 80 s | <= 512 MiB; `vector_search` Parquet <= 768 MiB | <= 1,024 MiB | Vectorized Python `h2odb` prototype measured 6.20 s / 389 MiB (SF 1); a compiled generator should beat it. Linux `vector_search` budgets are about 1.25x the worst accepted hosted run (run 49896986180, 0.4.4: SF 1 7.53 s / 6.07 s, SF 10 73.9 s / 61.8 s). |
| `tpch_skew` (delimited / Parquet) | <= 8 s / <= 10 s | <= 80 s / <= 100 s | <= 1,536 MiB | <= 2,048 MiB | Legacy SF 1: 43.56 s / 451 MiB. Approved TPC-H memory budget (`tpch` peak RSS envelope) while retaining the <= 8 s / <= 10 s (SF 1) and <= 80 s / <= 100 s (SF 10) wall limits. |
| `amplab`, `joinorder_synthetic` (delimited / Parquet) | <= 8 s / <= 10 s | <= 80 s / <= 100 s | <= 512 MiB | <= 1,024 MiB | Legacy SF 1: 15.84 s / 1,423 MiB and 17.48 s / 3,133 MiB; FK-graph passes need wall-time headroom while staying within streaming RAM limits. |
| `tpcds_obt` (`benchbox-datagen` Parquet / delimited) | <= 30 s (macOS arm64), <= 75 s (Linux x86_64) | <= 300 s (macOS arm64), <= 750 s (Linux x86_64) | <= 1,536 MiB | <= 1,536 MiB | Cells-per-second model from the `tpcds` row; bounded row-group writer. Approved rows of the library design note; a miss is reported, never adjusted. |

### Mandatory Validation Gates

A scheduled CI job installs the newest `benchbox-datagen` release inside the
range of decision 10 and runs the parity gate and the structure gate against
it, because users' resolvers adopt new patch releases without `uv.lock`
moving.

No benchmark may flip its default until corpus `data_generation_hash` export
gaps are closed and all applicable gates pass on the pinned floor version across
every supported platform:

- **Structure gate (all benchmarks, all backends):** Output passes
  `BenchmarkDataValidator`, matches `schema.py` column names/order/types,
  matches exact row counts (SF 0.01 and 0.1 on pull requests; SF 1 and 10 on
  floor bumps and in the scheduled job), and recovers cleanly from an interrupted
  `_generation_in_progress` marker.
- **OBT parity gate (`tpcds_obt`):** two-way `EXCEPT ALL` between the native
  OBT and the BenchBox DuckDB build (the `transformer.py` blob
  `54ea28c0a6dc9e689d9c45d68fb3be927f0f3467`) is 0 rows, with identical column
  types, at SF 0.01, 1 and 10, in both dimension modes and for every channel
  subset, in Parquet and delimited form. CI (`tpcds-obt-evidence.yml`) re-runs the literal oracle at SF 0.01 and 1; SF 10 is verified by the library's own check (benchbox-datagen pull request 47, 64-bit row fingerprints), an owner-approved substitution because the literal oracle does not finish on a hosted runner. Parquet and delimited bytes are
  identical at 1, 4 and default threads on macOS arm64 and Linux x86_64.
- **Exact parity gate (TPC-H and TPC-DS):**
  - **PR required check** (path-filtered to the TPC generators, the backend
    integration, or the `benchbox-datagen` pin): SHA-256 delimited byte
    identity against bundled `dbgen`/`dsdgen` at one thread and default
    threads, and bidirectional DuckDB `EXCEPT ALL` = 0 rows on Parquet for
    **TPC-H at SF 0.01 and 0.1** and **TPC-DS at SF 0.01, 0.1 and 1.0** (all
    24 tables, including `--compat c` NULL vs empty-string and UTF-8
    parity), plus validation of all 7 derived TPC consumers (`tpchavoc`,
    `read_primitives`, `write_primitives`, `transaction_primitives`,
    `datavault` smoke suites and `ai_primitives` datagen/dry-run).
  - **Refresh-set parity:** TPC-H `RF1`/`RF2` output is byte-identical to
    `dbgen -U` at SF 0.01 and 1.0 before the TPC cutover. TPC-DS `-update`
    output (refresh set 1 and 2, default and explicit seed) is byte-identical
    to `dsdgen` at SF 0.01 and 1.0 in `native-datagen-parity`; SF 10 and 100
    are required before the C toolchain is removed.
  - **Library-version bump and pre-cutover required check:** Extends the
    parity matrix to **TPC-H SF 0.01, 0.1, 1.0, and 10.0** and **TPC-DS SF
    0.01, 0.1, 1.0 and 10.0** (all 24 tables), adding secondary single-engine
    `result_digest.py` verification on the Parquet path. Scales above SF 10
    are not exhaustively byte-diffed against C binaries in CI and instead
    verify specification row counts and thread-count invariance.
- **Thread invariance gate (all benchmarks):** Delimited and Parquet bytes are
  identical at 1, 4 and default threads, on macOS arm64 and Linux x86_64.
- **Rewritten SSB and synthetic acceptance gate:** Exact table row counts and
  zero orphan foreign keys. Each per-column metric (null rate, distinct-count
  ratio, mean and quantiles) passes when it lies inside the legacy
  generator's minimum-to-maximum range across 5 seeds or inside the 99.9%
  prediction interval built from those 5 seeds; a boundary quantile on a
  low-cardinality column is compared by rank. A metric that fails the 5-seed
  rule may be rejudged with a 30-seed two-sided Mann-Whitney test at
  `p < 0.001`; a metric that still fails after rejudgment is escalated to the
  owner. A query must return rows on every library seed where legacy does on
  every seed; where legacy is sometimes empty, the library may be empty on no
  more seeds than legacy. Dual-engine agreement rules differ by suite:
  - **SSB** keeps the stricter exact DuckDB and DataFusion agreement gate
    across all 13 queries at SF 0.01, 0.1, 1.0, and 10.0.
  - **The eight synthetic benchmarks** (`h2odb`, `tsbs_devops`, `clickbench`,
    `tpch_skew`, `vector_search`, `coffeeshop`,
    `joinorder_synthetic`, `amplab`) require exact DuckDB and DataFusion
    row-count agreement and report value differences separately.
    Comparison-only query adjustments — identifier quoting, time or division
    casts, and deterministic tie-breaks — are approved when they preserve the
    benchmark question.
  The acceptance report goes in the PR; the owner is asked only when a
  criterion fails. Then golden per-table SHA-256 hashes and expected row counts
  are frozen.
- **Query conformance gate (TPC-H and TPC-DS):** The library reproduces the
  frozen corpus: TPC-H 22 queries plus 15a, default parameters, seeds 0, 1,
  42, 2^31-2 and 10,000 random seeds, Q11 at eight scales; TPC-DS all 99
  templates plus the variants in use, all three draw shapes, default and
  sampled seeds, streams 0-20, stream order. Parameter values must match
  exactly, then cleaned text. Every published bundle's recorded parameters
  replay to the same queries.
- **Scale-model gate (TPC-DS):** For every accepted scale (at least 0.01,
  0.05, 0.1, 0.25, 0.5, 1, 10, 100, 1000 and 3000), the library's row and key
  counts equal both the generated data and the values `rowcount()` yields in
  the 14 scale-dependent templates, so query parameter domains always match
  the data.
- **Performance and memory gate (ownership and execution):** Wall time
  (`mono_time()`) and peak RSS at both SF 1 and SF 10 across all 11 in-scope
  benchmarks (none has a registry upper scale cap) measured as `N=3` medians on
  a quiet host meeting the table above. No budget waivers are approved beyond
  the `tpch_skew` memory budget recorded in the table. A bounded-memory writer
  is approved to stay within the peak-RSS budgets provided it does not change
  output values, schema, the 122,880-row Parquet row-group layout, or writer
  provenance (`benchbox-datagen-<major>`). Owned and run by the PR author on
  the hosts defined below, for PRs touching the streaming converter, the
  `benchbox-datagen` pin or backend integration, with raw medians recorded in
  the PR body. A miss fails the gate and is reported to the owner with its
  measurements. It never justifies changing output values, schema, row-group
  layout or the Parquet writer to meet a budget.
  - **Hosts (owner decision 2026-12-01).** macOS arm64 is the maintainer
    host. A run counts as quiet-host evidence when it runs under the
    heavy-work lock (`make heavy-run`) and the 5-minute load average is below
    3.0 when it starts; load before and after is recorded. Linux x86_64 is the
    standard GitHub-hosted `ubuntu-latest` runner, measured on the released
    wheel by a manually dispatched workflow in this repository.
  - **What is measured.** Budgets are measured on the released wheel through
    the Python `write_tables` path, in a fresh process per run, at default
    threads. Standalone drivers and development builds are diagnostics only.
  - **Linux wall time.** Memory budgets are strict on both hosts. The Linux
    runner has fewer cores than the maintainer host, so a Linux miss on wall
    time alone is recorded in the PR and does not block an opt-in backend PR;
    it blocks that benchmark's default switch until the owner decides. This
    is not a waiver: the measurement and the decision are both recorded.
  - **Owner decisions (2026-12-08).** For Linux wall-time misses, the owner
    ruled that native beating legacy on the same runner class clears the
    default switch. Same-runner runs 48071897057 and 48114111619 (`ubuntu-latest`
    x86_64, 4 CPUs, 0.3.0 wheel) show H2ODB Parquet at SF 1 7.2 s against
    288.6 s and at SF 10 67.0 s against 2,813.9 s, and `vector_search` at 128
    dimensions (delimited) at SF 1 6.1 s against 46.1 s and at SF 10 61.2 s
    against 486.1 s, so H2ODB and `vector_search` default to `native`. For
    `vector_search` at 1,536 dimensions the owner accepted the measured memory
    miss as a documented exception and keeps it on `native`: SF 1 Parquet peak
    RSS 958.7 MiB on macOS and 820.3 MiB on Linux against 512 MiB, wall time
    56.5 s on macOS and 21.2 s on Linux, with SF 10 not measured. This
    exception covers `vector_search` only.
  - **Owner decision (2026-12-15).** The owner adjusted the hosted Linux
    wall budgets for TPC-H and TPC-DS delimited output to SF 1 <= 4 s and
    SF 10 <= 60 s, about 1.25x the worst accepted hosted runs (TPC-DS SF 1
    3.12 s; TPC-H and TPC-DS SF 10 46.8 s and 48.0 s; runs 49545661371 and
    49617115481, 4-CPU `ubuntu-latest`). Parquet stays at <= 4 s / <= 40 s,
    macOS arm64 budgets and every memory budget are unchanged, and the
    released-wheel budget check judges wall time and memory strictly against
    these values.
  - **Owner decision (2026-12-16).** The hosted pool assigns both Intel Xeon
    6975P and AMD EPYC 7763 runners. On EPYC, TPC-DS SF 1 takes 4.3-4.65 s
    with both the 0.4.2 and 0.4.4 wheels (runs 48983258936 and 49757995098),
    against 2.8-3.1 s on Intel, so the cost comes from the runner, not the
    library. TPC-H SF 1 shows the same runner gap: 3.57 s delimited and
    3.66 s Parquet on EPYC with 0.4.2, 3.47 s and 3.64 s with 0.4.4, against
    2.44 s and 2.51 s on Intel (run 49617115481), which leaves under 10%
    margin at 4 s. The owner raised the Linux SF 1 wall budget to <= 5 s for
    TPC-H and TPC-DS, delimited and Parquet. SF 10 and memory budgets are
    unchanged.
  - **Owner decision (2026-12-16), Vector Search on Linux.** The released
    0.4.4 wheel on hosted `ubuntu-latest` (run 49896986180) met every Vector
    Search memory budget but missed the macOS-derived wall budgets: width 128
    took 7.53 s (SF 1) and 73.9 s (SF 10) delimited, as 0.4.3 did on the same
    byte-identical output (7.9 s and 78.9 s). The owner set hosted Linux
    Vector Search budgets at about 1.25x the worst accepted run: SF 1 <= 10 s
    delimited and <= 8 s Parquet, SF 10 <= 95 s and <= 80 s, strict. macOS and
    memory budgets are unchanged.
  - **Owner decision (2026-12-26), plain SF 1 memory.** The SF 1 Parquet peak
    RSS limit for plain generation rises from 512 MiB to 768 MiB for
    `vector_search` only, because `benchbox-datagen` 0.4.11 writes wide tables
    on several cores: it peaked at 555 MiB on Linux (run 51922894131). The
    rise is temporary, until a library release bounds that memory again.
    `clickbench` peaked at 334 MiB in the same run and keeps 512 MiB. The
    limit applies on both hosts. No other budget changes, and the
    organized-generation limits are unchanged.
  - **Synthetic cutover evidence (2026-12-10).** Same-runner runs on
    GitHub-hosted `ubuntu-latest` x86_64 with 4 CPUs and the 0.4.0 wheel,
    N=3 medians, delimited output, native against the legacy generator
    (generation only), wall time at SF 1 and SF 10: CoffeeShop 1.3 s against
    88.0 s and 17.7 s against 855.6 s (run 48555798039); ClickBench 1.0 s
    against 84.3 s and 17.1 s against 850.6 s (48555803829); Join Order
    synthetic 0.6 s against 24.1 s at SF 1, with the legacy SF 10 run killed
    by the runner after peaking at 3,066 MiB at SF 1 (48555808493); AMPLab
    1.1 s against 28.1 s and 12.7 s against 270.6 s (48555813999); TSBS
    DevOps 1.1 s against 149.0 s and 33.9 s against 1,477.8 s (48555820166).
    Every native Parquet and delimited cell met its wall and peak RSS budget.
    CoffeeShop, ClickBench, Join Order synthetic, AMPLab and TSBS DevOps
    therefore default to `native`. TSBS DevOps `num_hosts`,
    `duration_days`, `interval_seconds` and `start_time` generate on `native`:
    BenchBox passes each value that differs from its default to the library,
    records it as `native_options` and in the data identity, and treats an
    `interval_seconds` of 0 as the default 10. `start_time` is a wall-clock
    value to whole seconds: BenchBox drops sub-second digits and any UTC offset
    before passing it, as the legacy generator's formatted timestamps do, and
    the library's day-hour load factor follows the wall-clock hour.
  - **NYC Taxi and FlightData synthetic evidence (2026-12-11).** NYC Taxi
    downloads real TLC months and FlightData downloads real BTS months at SF
    0.1 and above; a failed download is an error unless `allow_synthetic_fallback`
    is set, which generates the whole dataset with `benchbox-datagen` and
    records the synthetic source and generator version in the manifest.
    FlightData below SF 0.1 always generates with the library. The 0.4.1
    wheel (sha256 `e4b42b5a…c5fe` manylinux x86_64, `f97685f2…29d6` macOS
    arm64, both matching `uv.lock`) on GitHub-hosted `ubuntu-latest`, 4 CPUs,
    N=3 (runs 48792756132, 48795744011): NYC Taxi SF 1 3.5 s / 3.2 s at most
    136 MiB and SF 10 33.4 s / 31.2 s at most 155 MiB, all within the generic
    rows; FlightData SF 1 25.5 s / 11.9 s at most 174 MiB, within the owner
    rows of 45 s / 768 MiB and 60 s / 768 MiB. FlightData SF 10 took 203.5 s
    / 94.5 s on Linux and 92.3 s / 50.5 s on macOS arm64 (N=3 medians), within
    the owner rows of 450 s / 1,024 MiB delimited and 600 s / 1,024 MiB Parquet
    (decision of 2026-12-11), so the library fallback covers SF 10 and below. The legacy Python generator on the same runner
    took 333.9 s to 338.6 s at SF 1 (peak 129 MiB), so native is 13 times
    faster. The macOS arm64 SF 1 cells are 11.3 s and 6.2 s at most 216 MiB
    against 115 s for the legacy generator.
  - **Partial table selection (library 0.4.1).** A request for some of a
    benchmark's tables (SSB, H2ODB, Vector Search, CoffeeShop, AMPLab) is
    generated on `native` through the library's `tables` selector: only the
    requested tables are generated, their bytes equal a full run's, and the
    manifest lists only them. CoffeeShop `order_lines` no longer pulls in the
    two dimension tables as the legacy generator did.
  - **Vector Search scale (library 0.4.4).** Owner decision 2026-12-11: a
    Vector Search scale factor targets a fixed output size rather than a fixed
    number of vectors. Library 0.4.4 sizes the `vectors` table by the modeled
    row size and exposes the count as `benchbox_datagen.vector_search_vectors`;
    BenchBox called it for both backends so the two could not disagree, and
    `vector_queries` keeps its 100 rows. Output at the default 128 dimensions
    is unchanged; row counts for every other dimension differ from earlier
    releases (at SF 1: 34,599,983 vectors at width 1, 81,270 at 1,536 and 105
    at 1,048,576), so the generator data version is bumped and older caches
    with non-default dimensions regenerate. Owner decision 2026-12-12:
    `native` keeps its 65,536-dimension limit until a library release bounds
    Parquet row groups by bytes. Under the 2026-12-15 decision that unsupported
    native options fail rather than switch backends, widths from 65,537 to
    1,048,576 failed by name on the default and an explicit `native` request
    and needed an explicit `legacy` request. The legacy NumPy generator was
    then removed after BenchBox 0.5.1, so those widths fail on every
    request, and an explicit `legacy` request fails naming benchbox-datagen,
    until the library lifts its cap. Larger widths are invalid.
    The following released-wheel 0.4.3 measurements predate the row-size
    model and used the earlier component-count scaling. At SF 1, N=3: at 131,072
    dimensions delimited 6.1-6.5 s on macOS arm64 and 9.4-9.5 s on hosted
    Linux, Parquet peak RSS 669 MiB and 559 MiB, and 4,968 MiB at SF 10 on
    Linux, so that width does not meet the 5 s, 6 s and 512 MiB rows. At 1,536
    dimensions the owner keeps the documented exception at the new numbers:
    SF 1 Parquet peak RSS 644 MiB on macOS and 571 MiB on Linux against
    512 MiB, delimited 4.95 s on macOS and 7.97 s on Linux (5 s row). Hosted
    Linux SF 10 also missed the delimited wall-time row (median 78.35 s
    against 50 s); Parquet met both SF 10 rows. The total footprint is not
    constant: each row adds an ID, category and document ID, and narrow
    vectors have many more rows. Hosted Linux N=3 also missed the wall-time
    rows at dimensions 1, 2 and 7 in both formats at SF 1 and SF 10, and at
    128 dimensions in delimited at both scales. For example, at one dimension
    SF 1 delimited was 4.96 GB and 18.53 s. No matching narrow-width legacy
    measurements were collected. For this release the owner accepts these
    timing misses at widths 1, 2, 7 and 128 without changing the budgets or
    the native default. These rows are not certified.

## Consequences

- BenchBox owns one Rust library for every in-scope generator and both TPC
  query generators, with one determinism model, one scale model, one Parquet
  writer and one cutover pattern. It carries the cost of a second repository,
  abi3 wheel builds for eight targets, pin bumps of the upstream TPC crates,
  and implementing TPC-DS fractional scales, refresh sets and query
  generation that upstream lacks.
- TPC generation keeps the upstream crates' measured speed (TPC-H SF 1
  1.34 s, TPC-DS SF 1 0.91 s at default threads) without a subprocess, a
  trailing-delimiter strip, or a CSV-to-Parquet round trip.
- Streaming Parquet conversion fixes four broken benchmark conversions and
  removes the >2 GiB SF 1 memory wall, while explicitly surfacing the
  122,880-row-group layout change as a published-run re-baseline decision for
  the owner. Since 2027-01-01 the [results policy](adr-results-policy.md) decides
  that: file layout never splits or replaces published results. It stays the
  converter for legacy-backend data and `benchbox convert`.
- Library-written Parquet has its own writer identity, so the first cutover of
  each benchmark is a Parquet corpus re-baseline for that benchmark.
- Results record `config.queried_file_layout` wherever timed operations read
  generated files: external table mode, DataFusion, Polars SQL, the DataFrame
  loaders, managed Spark, Athena with `data_format=text`, TPC-DI, and Write
  Primitives aggregate-state operations. Engines that import into their own
  tables record nothing.
- Until retirement, the C compile pipeline, its manual TPC-DS source copy and
  the Windows `dsqgen` retry workaround stay; afterwards BenchBox ships no
  native TPC binaries and no per-OS build.
- `tpcds_obt` leaves the list of derived TPC consumers whose smoke suites run
  against `dsdgen` output; it is validated by the OBT parity gate instead, and
  generating it needs the library wheel.
- BenchBox's TPC runs stop using the TPC-supplied query generators; the
  conformance corpus is the evidence of equivalence.
