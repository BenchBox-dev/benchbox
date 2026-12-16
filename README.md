<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

```text
█                   █    █
█▀▀▄ █▀▀█ █▀▀▄ █▀▀▀ █▀▀▄ █▀▀▄ ▄▀▀▄ ▀▄▄▀
█▄▄▀ █▄▄▄ █  █ █▄▄▄ █  █ █▄▄▀ ▀▄▄▀ ▄▀▀▄
```

# BenchBox

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Beta Software](https://img.shields.io/badge/Status-Beta-blue.svg)](https://github.com/BenchBox-dev/benchbox/issues)
[![codecov](https://codecov.io/github/BenchBox-dev/BenchBox/graph/badge.svg?token=3NY6DK7MDO)](https://codecov.io/github/BenchBox-dev/BenchBox)
[![PyPI Release](https://img.shields.io/pypi/v/benchbox)](https://pypi.org/project/benchbox/)
[![PyPI Downloads](https://img.shields.io/pepy/dt/benchbox.svg?label=PyPI%20Downloads)](https://pypi.org/project/benchbox/)

BenchBox is an open-source Python toolkit for benchmarking analytical data
platforms. It generates and loads data, runs repeatable workloads, validates
execution, and records [comparable results](https://benchbox.dev/docs/concepts/benchmark-methodology.html#when-two-results-are-comparable)
through one workflow.

Use BenchBox to evaluate local databases, cloud data warehouses, and DataFrame
runtimes with the same benchmark definitions. It is built for data engineers,
platform evaluators, and performance practitioners who need evidence they can
inspect and reproduce.

BenchBox focuses on online analytical processing (OLAP). If you need an
online transaction processing (OLTP) benchmark, see the
[comparison of database benchmarking tools](https://benchbox.dev/docs/concepts/benchmarking-tools-compared.html).

## Why BenchBox?

- **Run recognized workloads.** Use TPC-H, TPC-DS, TPC-DI, ClickBench, SSB,
  Join Order Benchmark, and BenchBox's focused primitive workloads.
- **Compare different kinds of engines.** Run the same benchmark against SQL
  databases, cloud warehouses, and native DataFrame APIs.
- **Control the full run.** Generate data, create schemas, load tables, execute
  queries, validate results, and capture metrics from one command.
- **Reproduce results.** Record the benchmark, scale, platform, configuration,
  tuning, environment, timings, and validation evidence in structured result
  bundles.
- **Inspect before you spend.** Preview planned queries, files, phases, and
  configuration with dry-run support.
- **Analyze and share evidence.** Compare runs, render terminal charts, export
  reports, and contribute results to the public Results Explorer.

## Quick Start

The quickest local path uses DuckDB and a small TPC-H dataset.

### 1. Install BenchBox with DuckDB

Using [uv](https://docs.astral.sh/uv/):

```bash
uv add benchbox --extra duckdb
```

Using pip:

```bash
python -m pip install "benchbox[duckdb]"
```

DuckDB is an optional dependency. A plain `benchbox` installation includes
SQLite but does not include DuckDB.

The commands below use the `benchbox` executable installed by either method.
If you used `uv add` and have not activated the project environment, prefix
each command with `uv run --`.

### 2. Run a benchmark

```bash
benchbox run \
  --platform duckdb \
  --benchmark tpch \
  --scale 0.01
```

This command generates about 10 MB of TPC-H data, loads it into DuckDB, runs
the benchmark, validates the execution, and stores the result under
`benchmark_runs/`.

### 3. Inspect the result

```bash
benchbox results
```

The summary lists each recent run's benchmark, platform, timestamp, duration,
query count, and BenchBox version.

To preview a run without executing it:

```bash
benchbox run \
  --dry-run ./preview \
  --platform duckdb \
  --benchmark tpch \
  --scale 0.01
```

### DuckDB versions and database files

BenchBox supports DuckDB 1.x and 2.x. DuckDB 2.x writes new database files in a
storage format that DuckDB 1.x cannot open: a 1.x process reports
`Trying to read a database file with version number 999`. Running BenchBox on
DuckDB 2.x therefore makes these files unreadable by DuckDB 1.x:

- the `.duckdb` database (and its `.wal` file) that a DuckDB run creates, including
  databases BenchBox reuses between runs when 2.x creates them;
- DuckLake catalogs (`metadata.ducklake`) created by the DuckLake platform and the
  DuckLake format converter;
- the DataFrame SQL-parity database `_write_primitives_df_parity.duckdb` that the
  write-primitives benchmark leaves in its data directory.

A file that DuckDB 1.x created stays readable by 1.x after DuckDB 2.x opens and
writes it. Result JSON files, the SQLite results store, generated Parquet and
CSV data, and the Results Explorer snapshot (written in the DuckDB 1.0 storage
format) are not affected. To hand a database to someone on DuckDB 1.x, run it
with a 1.x `driver_version` or export it with `EXPORT DATABASE` and import the
export there.

Continue with the [five-minute guide](https://benchbox.dev/docs/usage/getting-started.html), or see
the [installation guide](https://benchbox.dev/docs/usage/installation.html) for other platforms and
package extras.

## What can you benchmark?

### Benchmarks

BenchBox includes several kinds of analytical workloads:

- **TPC standards:** TPC-H, TPC-DS, and TPC-DI
- **Academic benchmarks:** SSB, AMPLab, and Join Order Benchmark
- **Industry and real-world workloads:** ClickBench, H2O DB Benchmark, NYC
  Taxi, Flight Data, TSBS DevOps, and CoffeeShop
- **Focused primitives:** read, write, transaction, metadata, and AI operations
- **AI and machine learning:** Vector Search
- **Experimental variants:** TPC-DS One Big Table, TPC-Havoc, TPC-H Skew, and
  TPC-H Data Vault

See the [benchmark catalog](https://benchbox.dev/docs/benchmarks/index.html) for workload details,
resource guidance, and selection help.

### TPC-DI

TPC-DI measures data integration. A run loads a warehouse from source files,
applies two incremental updates, and then checks the warehouse with the
specification's audit.

BenchBox's TPC-DI ETL is based on Shannon Barrow's
[databricks-tpc-di](https://github.com/shannon-barrow/databricks-tpc-di) (MIT).
Mimoune Djouallah's DuckDB implementation,
[djouallah/tpcdi](https://github.com/djouallah/tpcdi) (MIT), was the reference
for adapting that SQL to DuckDB, and BenchBox compares its DuckDB results with
it. The audit SQL from the specification's appendices is the copy shared by
[abroniewski/TPC-DI-MS-SQL-Benchmark](https://github.com/abroniewski/TPC-DI-MS-SQL-Benchmark).

Every TPC-DI result carries this label: "Derived from TPC-DI. Not an audited TPC
result; not comparable to TPC Benchmark Results."

- **Platform and status.** TPC-DI is in beta. It runs in SQL mode on DuckDB,
  DataFusion and ClickHouse Local (chDB).
- **No Java.** TPC-DI source data is generated by `benchbox-datagen`, which
  installs with BenchBox and needs no Java and no download from the TPC. Its
  staging data files match DIGen byte for byte at scale factors 3 and 5. Only
  `--datagen-backend legacy` runs the TPC's DIGen and PDGF, which need your own
  Java 8 (set `JAVA_HOME` or put `java` on your `PATH`; DIGen failed on every
  newer Java tried: 17, 21, 25 and 27).
- **Licence notice.** On the legacy backend BenchBox prints the licence notice on
  every generation and then continues. The licence texts are in `benchbox/_binaries/tpc-di/tools/`
  (`EULA.txt`, `PDGF-LICENSE.txt`, `PDGF-THIRD-PARTY-LICENSE.txt` and
  `SOURCING.md`) and in `COPYRIGHT.md`.
- **PDGF conditions.** These apply to the legacy backend. bankmark's licence for PDGF limits its use to generating
  TPC-DI data, "for internal, academic, and research purposes only". It forbids
  modifying, decompiling or disassembling PDGF, and redistributing it on its
  own. Read the licence before you generate data.
- **Scale factors.** 3, 5, 10 and 100 are the standard scale factors; 5 is the
  default. 0.01, 0.1 and 1 are test scales: BenchBox derives them from the
  native scale factor 3 output by a seeded, deterministic downsample. For each
  batch it picks securities in seeded order until the proportional trade budget
  is met (securities with cancelled, commission or fee trades first), samples
  trades inside them, and keeps every daily market row of the securities the kept
  trades and watch pairs reach. Watch pairs are sampled the same way and cash
  transactions by account, each under its own per-batch budget proportional to
  the scale. It keeps every foreign key closed, the audit's rare cases and, only
  where the sample still lacks them, customers for enough local tax rates to
  reach 301, so the full audit still passes. The staging manifest records
  target, sampled and kept counts for trades, cash transactions and watch pairs,
  and the forced counts for trades. Test-scale data is not DIGen
  output and is not conformant to any TPC-DI scale factor. A test-scale result
  carries the label "Subscale" (compliance class `unofficial_subscale`), ranks
  only in the subscale lane and is never published. The staging manifest records
  the source provider and version, the digest of the scale factor 3 data files,
  the seed, the target scale and the sampler version, and its
  `Generator_audit.csv` states the source generator's parameters at scale
  factor 3. The sample's identity does not depend on the native library
  version. Scales between 0 and 3 other than the test scales are refused.
  Other scales are
  non-standard, including non-whole scales such as 3.5 supplied in a result
  bundle. They carry the label "Non-standard scale: compared only at the same
  scale" and are never ranked. BenchBox applies no scale floor in validation,
  publication or ranking. Generation still uses the producer's supported range:
  0.01, 0.1, 1 and whole-number scales of 3 or more.
- **One command.** TPC-DI times the historical load from the end of
  initialization, so BenchBox refuses a power phase whose initialization ran in
  another invocation. Run the phases together:

  ```bash
  benchbox run --platform duckdb --benchmark tpcdi --scale 0.01 --phases generate,load,power --platform-option allow_third_party_extensions=true
  ```

  For DataFusion or ClickHouse Local, replace `--platform duckdb` with
  `--platform datafusion` or `--platform clickhouse-local` and omit the
  `--platform-option` flag. The legacy backend does not generate test scales.

  TPC-DI runs once per invocation. `--iterations` above 1, warm-up runs, other
  phases and `--official` are refused.
- **XML input.** During the timed historical load, DuckDB reads `CustomerMgmt.xml`
  with the `webbed` community extension. You must explicitly allow third-party
  extensions as shown above. DataFusion and ClickHouse Local use BenchBox's XML
  reader instead.
- **Result.** A TPC-DI run writes result schema 2.14 or later. The `benchmark.tpcdi` block
  records the source, timing, audit, visibility and validity evidence, including
  separate hashes for the original audit SQL and the statements the engine ran.
  `summary.tpc_metrics` holds `th`, `ti1`, `ti2` and `tpc_di_rps`. The timed rows
  are `TDI_HISTORICAL`, `TDI_INCREMENTAL_1` and `TDI_INCREMENTAL_2`. The metric
  is absent when the audit fails or the run is not valid: an incremental update
  over 3600 s, or a late visibility query, makes the run not valid.
- **Rankings.** `benchbox report rankings` never ranks TPC-DI. The Results
  Explorer ranks by TPC_DI_RPS at the standard scale factors 3, 5, 10 and 100.
- **Publication evidence.** BenchBox checks that the bundle agrees with itself
  and that its source evidence (report hash and row counts) matches a measured
  reference: for `benchbox-datagen` at 3, 5, 10 and 100, and for DIGen at 3 and 5.
  A DIGen bundle at 10 or 100 has no reference and rests on internal consistency.
  Neither check attests that the run happened as recorded. The evidence is
  self-reported both where it matches a reference and where no reference exists.
  Publishing a result needs a full audit pass, a valid run and the owner's approval.

### Platforms

BenchBox uses adapters to run workloads across three broad groups:

- local and embedded SQL engines, such as DuckDB, SQLite, and DataFusion;
- cloud warehouses and distributed SQL engines, such as Snowflake, BigQuery,
  Databricks, Redshift, ClickHouse, Spark, Trino, and PrestoDB; and
- native DataFrame runtimes, such as Polars, Pandas, PySpark, DataFusion,
  Dask, and cuDF.

Support status and published evidence answer different questions. A supported
adapter can be available before the public results corpus contains a run for
that platform. Check the [platform guides](https://benchbox.dev/docs/platforms/index.html),
[platform comparison matrix](https://benchbox.dev/docs/platforms/comparison-matrix.html), and
[public support contract](https://benchbox.dev/docs/reference/public-contracts.html) before planning
a comparison.

<!-- benchbox-registry-counts:start -->

- Platform registry: **54** metadata entries; **50** SQL-capable; **18** DataFrame-capable; **14** dual-mode; support status counts: stable=5, beta=29, experimental=19, deprecated=1.
- Benchmark registry: **23** metadata entries; **22** public discovery entries.

<!-- benchbox-registry-counts:end -->

These counts come from BenchBox's registries and are checked in the test suite.
Use `benchbox platforms list` and `benchbox benchmarks list` for the current
names and support details.

[Hardcharger](https://github.com/gizmodata/hardcharger) is GizmoData's distributed SQL
analytics server. BenchBox runs against a single server or a cluster, version 2.15.0 or
later. Install its Python ADBC client with `uv add 'benchbox[hardcharger]'`.

To benchmark a server you already run, set `HARDCHARGER_USERNAME` and
`HARDCHARGER_PASSWORD`, or `HARDCHARGER_AUTH_TOKEN`, and use a dedicated schema:

```bash
uv run -- benchbox run --platform hardcharger --benchmark tpch --scale 0.01 \
  --platform-option host=analytics.example.com --platform-option schema=bench_tpch \
  --phases generate,load,power --non-interactive
```

To try it on one machine, add the server package with `uv add hardcharger` and start the
server from Python:

```python
import hardcharger

from benchbox import TPCH
from benchbox.platforms.hardcharger import HardchargerAdapter

with hardcharger.Server() as server:
    benchmark = TPCH(scale_factor=0.01)
    benchmark.generate_data()
    adapter = HardchargerAdapter(
        host=server.host,
        port=server.port,
        username=server.username,
        password=server.password,
        schema="bench_tpch",
        tls=False,
        allow_insecure_connection=True,
    )
    results = adapter.run_benchmark(benchmark=benchmark)
    print(results.successful_queries, results.total_queries)
```

The default port is 31337. Query timings include Chargewire transfer and Arrow result
retrieval. Results record whether the endpoint is a cluster and its distribution policy.
Check the server's query history to see which queries ran on workers.

## Results you can inspect and compare

Each run records more than a headline time. Result bundles can include query
timings, validation status, resource measurements, platform configuration,
tuning evidence, environment metadata, cost data, and captured query plans.
The available fields depend on the platform and run configuration.

Use the CLI to inspect, visualize, and export local results:

```bash
uv run -- benchbox results
uv run -- benchbox visualize benchmark_runs/results/*.json
uv run -- benchbox export --last --format html
```

The public [BenchBox Results Explorer](https://benchbox.dev/results/) lets you
inspect published runs and their provenance. Comparisons are meaningful only
when the workload, scale, phase, configuration, tuning, hardware, and evidence
are compatible; a shared benchmark name alone is not enough.

To contribute a complete run, follow the
[result contribution guide](https://benchbox.dev/docs/contributing-results.html). It explains local
validation, privacy safeguards, trust labels, and how to submit a pull request
against `develop`.

## Learn more

| Goal | Start here |
| --- | --- |
| Install BenchBox | [Installation and environment setup](https://benchbox.dev/docs/usage/installation.html) |
| Run your first benchmark | [Getting started in five minutes](https://benchbox.dev/docs/usage/getting-started.html) |
| Learn the CLI | [CLI quick reference](https://benchbox.dev/docs/usage/cli-quick-start.html) |
| Choose a benchmark | [Benchmark catalog](https://benchbox.dev/docs/benchmarks/index.html) |
| Choose a platform | [Platform selection guide](https://benchbox.dev/docs/platforms/platform-selection-guide.html) |
| Use a DataFrame runtime | [DataFrame platforms](https://benchbox.dev/docs/platforms/dataframe.html) |
| Use the Python API | [Python API reference](https://benchbox.dev/docs/reference/python-api/index.html) |
| Find examples | [Examples guide](https://benchbox.dev/docs/usage/examples.html) |
| Troubleshoot a run | [Troubleshooting guide](https://benchbox.dev/docs/usage/troubleshooting.html) |
| Understand the design | [Architecture overview](https://benchbox.dev/docs/concepts/architecture.html) |
| Add a platform | [Adding new platforms](https://benchbox.dev/docs/development/adding-new-platforms.html) |
| Create a custom benchmark | [Custom benchmark guide](https://benchbox.dev/docs/advanced/custom-benchmarks.html) |

The [documentation index](docs/README.md) links to the complete user,
reference, design, and contributor documentation.

## Installation and platform setup

The quick start intentionally installs only the DuckDB extra. BenchBox offers
separate extras for cloud services, database drivers, DataFrame libraries, and
development tools so that you install only what you need.

See the [installation guide](https://benchbox.dev/docs/usage/installation.html) for the supported
package managers and extras. Then use the dependency checker for your target
platform:

```bash
uv run -- benchbox check-deps --platform databricks
```

Platform guides cover credentials, connection settings, and platform-specific
options. Do not put credentials in configuration files that you commit.

### Saved platform credentials

`benchbox setup --platform <name>` saves credentials to `~/.benchbox/credentials.yaml`. The file is
**not encrypted**: Snowflake, Redshift, SingleStore and Athena secrets, AWS keys and the Databricks token are
stored as plain YAML text. BenchBox creates `~/.benchbox` with mode `0700` and the file with mode `0600`, and
tightens a wider existing file on the next write with a warning, but any process you run can still read it.

To keep a secret out of the file, write an environment reference as the value instead:

```yaml
snowflake:
  account: myorg-myaccount
  username: benchmark_user
  password: ${SNOWFLAKE_PASSWORD}
```

The reference is expanded from the environment each time the file is read, and is kept as written when
BenchBox saves the file again. `benchbox run` reads Snowflake settings only from this file and ignores
`SNOWFLAKE_*` variables on their own; `benchbox setup` can read them for you, and `${VAR}` references are how
`run` picks them up. The hosted-submit token is the one secret stored in the operating system keyring.

## Project status

> **BenchBox is BETA software.** The CLI and core workflows are usable, but
> public APIs may change before 1.0.

Current release: v0.6.0rc1.

Support labels describe the stability of each public surface. The
`benchbox.experimental` namespace has no compatibility guarantee and can change
or be removed without notice. Read the
[public contracts and support taxonomy](https://benchbox.dev/docs/reference/public-contracts.html)
before depending on an experimental or beta interface.

See [PyPI](https://pypi.org/project/benchbox/) for published releases and
[DISCLAIMER.md](DISCLAIMER.md) for project limitations. Release and versioning
details live in the
[backward-compatibility policy](https://benchbox.dev/docs/reference/backward-compatibility.html).

## Contributing

Bug reports, documentation improvements, platform adapters, benchmark work,
and result contributions are welcome.

- Read [CONTRIBUTING.md](CONTRIBUTING.md) before changing the codebase.
- Use [GitHub Issues](https://github.com/BenchBox-dev/benchbox/issues) for bugs
  and feature requests.
- Use [GitHub Discussions](https://github.com/BenchBox-dev/benchbox/discussions)
  for questions and ideas.
- Follow the [result contribution guide](https://benchbox.dev/docs/contributing-results.html) to add a
  benchmark run to the public corpus.

## Disclaimer

BenchBox is an independent open-source project. It is not affiliated with the
Transaction Processing Performance Council or with Joe Harris's past or
present employers. See [DISCLAIMER.md](DISCLAIMER.md) for details.

## License

BenchBox is available under the [MIT License](LICENSE).

The TPC-H and TPC-DS generators (`dbgen`, `qgen`, `dsdgen`, `dsqgen`) and query
templates ship in `benchbox/_binaries/` under the TPC End User License Agreement
(`EULA.txt` beside the templates), with a `NOTICE.txt` for each benchmark. THE TPC
SOFTWARE IS AVAILABLE WITHOUT CHARGE FROM TPC.

The TPC-DI audit, validation and visibility SQL (Appendix A, B and C) ships
unmodified in `benchbox/_binaries/tpc-di/` under the TPC End User License
Agreement (`EULA.txt` beside it), in the wheel and the source distribution. THE
TPC SOFTWARE IS AVAILABLE WITHOUT CHARGE FROM TPC. The SQL comes from a shared
copy, not a TPC download. See [`_sources/README.md`](_sources/README.md) for
its provenance and hashes.

The official TPC-DI tools archive (DIGen and PDGF, `TPC-DI_Tools_v1.1.0.zip`) ships
unmodified in `benchbox/_binaries/tpc-di/tools/` with the TPC End User License
Agreement, the bankmark PDGF licence (`PDGF-LICENSE.txt`: use limited to
generating TPC-DI data for "internal, academic, and research purposes only"; no
modification, decompilation or redistribution) and `SOURCING.md`. The package
licence stays MIT. TPC-DI source data is generated by `benchbox-datagen`, which
needs no Java and reproduces DIGen 1.1.0 (its staging data files match DIGen
byte for byte at scale factors 3 and 5). Only the explicit `--datagen-backend legacy`
backend runs the archive's DIGen with your Java 8. See [TPC-DI](#tpc-di) for how
BenchBox runs the tools.
