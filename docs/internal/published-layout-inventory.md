<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Published results and later file layout changes

BenchBox changed how it writes Parquet several times after results were published. This page lists which published
results came from a layout that a new run would no longer write. It covers all 684 result bundles (371 cells) in
`results-data/bundles` at commit `8f2fe0ffed`. A cell is one combination of benchmark, scale factor, platform, mode and
table format.

- 561 bundles are unaffected. 123 bundles, in 65 cells, are affected.
- Only 9 of the 123 record their codec, and no bundle records row groups directly. The other 114 were classified from
  the writer code in force when they ran, not from the bundle.
- #5352 (Zstandard by default) accounts for most of the change: 99 bundles whose queries read the changed files, and 24
  where only the load input changed.
- #5194 (organized Parquet row groups) affects no published bundle, because none records organized files.
- #5427 changed the row groups that DataFusion SQL writes when it converts compressed text: one group per 1 MiB block.
  On TPC-H `lineitem` at scale factor 1 that is 688 groups, against 49 at the standard 122,880 rows. In a small test,
  five queries were 9% to 46% slower than with the standard size.
- Nothing was replayed for this page. No Spark cell is validated.

## Before and after

| Point | Bundles | Native Parquet bundles |
|---|---|---|
| Before #4506 (122,880-row conversion) | 470 | 0 |
| Before #4963 | 620 | 1 (`ca86d5fd`) |
| After #4963 (`47308160c1`) | 628 | 9 |
| Before #5194 | 640 | 9 |
| Before #5352 | 654 | 9 |
| Now | 684 | 9 |

- #4963 added 6 TPC-H and 2 TPC-DS bundles and removed none.
- The only removal across these points is Polars TPC-H SF 0.1 `3d7d3e84`, withdrawn for a bad query plan (`CORPUS_NOTES.md`).
- `publication/ledger-seed.json` lists the same number of bundles: 666 `accepted`, 18 `legacy_overlay`, 0 published only.

## Counts by benchmark and class

| Benchmark | Unaffected | Codec and row groups | Codec only | Load input only | Total |
|---|---|---|---|---|---|
| amplab | 22 | 3 | 0 | 0 | 25 |
| clickbench | 62 | 2 | 0 | 0 | 64 |
| coffeeshop | 26 | 6 | 0 | 0 | 32 |
| datavault | 16 | 2 | 0 | 0 | 18 |
| flightdata | 18 | 3 | 0 | 0 | 21 |
| h2odb | 21 | 3 | 0 | 0 | 24 |
| joinorder | 9 | 0 | 0 | 0 | 9 |
| metadata_primitives | 3 | 0 | 0 | 0 | 3 |
| nyctaxi | 18 | 3 | 0 | 0 | 21 |
| read_primitives | 22 | 4 | 0 | 0 | 26 |
| ssb | 84 | 9 | 0 | 0 | 93 |
| tpcdi | 44 | 0 | 4 | 0 | 48 |
| tpcds | 34 | 7 | 5 | 0 | 46 |
| tpcds_obt | 0 | 0 | 7 | 23 | 30 |
| tpch | 110 | 18 | 11 | 1 | 140 |
| tpch_skew | 27 | 6 | 0 | 0 | 33 |
| tpchavoc | 18 | 6 | 0 | 0 | 24 |
| transaction_primitives | 9 | 0 | 0 | 0 | 9 |
| tsbs_devops | 9 | 0 | 0 | 0 | 9 |
| write_primitives | 9 | 0 | 0 | 0 | 9 |
| **Total** | **561** | **72** | **27** | **24** | **684** |

"Load input only" means the source file changed, but the timed queries read the engine's own tables.

By cell: 306 unaffected, 34 codec and row groups, 19 codec only, 12 load input only.

## Evidence for the 561 unaffected bundles

| Bundles | Why unaffected |
|---|---|
| 372 | Text is loaded into the engine's own storage (DuckDB, ClickHouse, SQLite, Snowflake, BigQuery, Databricks and similar). No bundle has an `external_format` field, which external runs record (`builder.py:208` at v0.4.1). I did not check that field for runs before v0.4.1. |
| 164 | DataFrame runs read BenchBox's own cache. It has defaulted to Zstandard since v0.1.1 (`benchbox/core/dataframe/data_loader.py`), with groups of up to 1,048,576 rows before and after #5016. |
| 9 | Join Order uses fixed canonical Parquet with 100,000-row groups (`joinorder/benchmark.py:87-88`). |
| 9 | TPC-DI DataFrame runs dated after #5352. Their codec is inferred from the date and from DataFusion SQL run `c0a31cf2`, made in the same minute, which records `zstd`. |
| 5 | TPC-DI on DataFusion SQL keeps tables in memory (`datafusion_tpcdi.py:84`). |
| 1 | DuckLake TPC-DI `64a57902` records `write_parquet_compression: zstd`. |
| 1 | LakeSail TPC-H `ede75588` loads text, and the Sail server picks the codec. `lakesail.py` is not in the #5352 diff. |

## Affected cells
Entries are `run ID@introducing commit`. BenchBox versions by commit:

| Version | Commits |
|---|---|
| Not recorded | `568aa383a6`, `e24c1c305d`, `5c09edb279`, `9192dfa8a0`, `eb4c96a7e3` |
| 0.4.0 / 0.4.1 | `db2bb914de` (BigQuery / Databricks and Snowflake) |
| 0.4.1 | `0687003145` |
| 0.4.2 | `b14349cf05`, `47ee38575d` |
| 0.5.0rc1 | `431cbe4c79`, `8f27bed5f5` |
| 0.5.0 | `6923ab16fd` |
| 0.5.1 | `d0358749a6`, `99e11075e5`, `7395c2dc76`, `795daaccbc`, `35edab8889`, `47308160c1` |
| 0.6.0rc1 | `1c1a49ce3c` |
| 0.6.0 | `72428496e6`, `e4ae4710ed`, `c06b6002cc` |

### Codec and row groups: DataFusion SQL from compressed text (34 cells, replayable locally)
- **Writer:** BenchBox's PyArrow conversion. Neither codec nor row groups are in the bundle.
- **Before:** Snappy, with whole-file conversion up to 256 MiB (`benchbox/platforms/datafusion.py` at v0.6.0).
- **Now:** Zstandard, with one group per CSV block.
- **Exceptions:** source files over 256 MiB were already streamed, so for TPC-DS SF 10 the row-group change applies only to smaller tables. Tables that fit in one block change codec only.

| Cell | Bundles |
|---|---|
| amplab 0.01 | d8167419@568aa383a6 |
| amplab 0.1 | fa4689a1@568aa383a6 |
| amplab 1 | 9ec660c1@568aa383a6 |
| clickbench 1 | 8014d1c9@568aa383a6, 093d2262@431cbe4c79 |
| coffeeshop 0.01 | bb01b471@568aa383a6, 95d5bdc8@431cbe4c79 |
| coffeeshop 0.1 | 387c45c7@568aa383a6, 001e082b@431cbe4c79 |
| coffeeshop 1 | e1266562@568aa383a6, c6832587@431cbe4c79 |
| datavault 0.01 | a0f056fa@e24c1c305d |
| datavault 0.1 | 497e5dd1@e24c1c305d |
| flightdata 0.01 | 7f81f4d8@e24c1c305d |
| flightdata 0.1 | db37a951@e24c1c305d |
| flightdata 1 | 28183319@e24c1c305d |
| h2odb 0.01 | 070a3162@568aa383a6 |
| h2odb 0.1 | 14b4960d@568aa383a6 |
| h2odb 1 | 03d5179d@568aa383a6 |
| nyctaxi 0.01 | a82f9269@e24c1c305d |
| nyctaxi 0.1 | 7c79a921@e24c1c305d |
| nyctaxi 1 | ccd26c8d@e24c1c305d |
| read_primitives 0.01 | cb4cfcba@568aa383a6, ac8474d7@431cbe4c79 |
| read_primitives 0.1 | 1cdd70ad@568aa383a6, a45d3e71@431cbe4c79 |
| ssb 0.01 | 82531925@568aa383a6, 98002c02@5c09edb279, 85c82a85@0687003145, 19926ade@7395c2dc76 |
| ssb 0.1 | 81c32dbc@568aa383a6, e8cf30ce@5c09edb279, 770fd91a@0687003145, 65ff8cdc@7395c2dc76 |
| ssb 1 | 677be683@568aa383a6 |
| tpcds 1 | f8619d78@9192dfa8a0, 5207d224@568aa383a6, 6bed4cfc@5c09edb279, 754e0bfc@0687003145, 2fce59f7@431cbe4c79 |
| tpcds 10 | 15b41887@eb4c96a7e3, 9b8837db@431cbe4c79 |
| tpch 0.01 | e8a7d048@568aa383a6, 3e852d75@5c09edb279, cfca5d59@0687003145, c5cbcc9f@b14349cf05, 8b8f54de@431cbe4c79, bf29d14c@99e11075e5, 2f5029cd@7395c2dc76, 40093193@1c1a49ce3c |
| tpch 0.1 | adcfb35e@568aa383a6, dcb84b62@5c09edb279, a41c5d64@0687003145, 1965c33f@b14349cf05, 1bf2c529@431cbe4c79, 35023301@99e11075e5, 48ce74b3@7395c2dc76, 680c7bdb@1c1a49ce3c |
| tpch 1 | 1d62bd4f@568aa383a6, 5ef63e23@431cbe4c79 |
| tpch_skew 0.01 | 70eb699a@568aa383a6, e1a0a0b3@431cbe4c79 |
| tpch_skew 0.1 | 16785577@568aa383a6, b6e365e8@431cbe4c79 |
| tpch_skew 1 | 2b46b000@568aa383a6, 5441c82c@431cbe4c79 |
| tpchavoc 0.01 | 721d2f5e@e24c1c305d, 70d6c9e1@431cbe4c79 |
| tpchavoc 0.1 | 6b5bd124@e24c1c305d, b7c3e0be@431cbe4c79 |
| tpchavoc 1 | 28733b91@e24c1c305d, 7c126887@431cbe4c79 |

### Codec only (19 cells)

| Cell | Bundles | Evidence | Replay |
|---|---|---|---|
| tpch 0.01 DataFusion Parquet | ca86d5fd@35edab8889 | Codec recorded as Snappy. The data hash decodes to writer `benchbox-datagen-0`, 122,880 rows. | Local |
| tpch 0.1 DataFusion Parquet | 8e4b1a87@47308160c1 | Same | Local |
| tpch 1 DataFusion Parquet | e2bdb0fe@47308160c1 | Same | Local |
| tpcds 1 DataFusion Parquet | 406627f4@47308160c1 | Same | Local |
| tpcds 10 DataFusion Parquet | 95ab9877@47308160c1 | Same | Local |
| tpcds_obt 0.01 DataFusion | 78695483@6923ab16fd, 7f6b042f@795daaccbc | See OBT note below | Local |
| tpcds_obt 0.1 DataFusion | 4a0d3139@6923ab16fd, 7d3f9d43@795daaccbc | See OBT note | Local |
| tpcds_obt 1 DataFusion | 4e6d3fff@e24c1c305d, b6577a1e@8f27bed5f5, 7da1a284@795daaccbc | See OBT note | Local |
| tpch 1 DuckLake | 137bc87e@568aa383a6 | No codec recorded. #5352 now sets Zstandard. The old DuckLake default is inferred to be Snappy, not measured. | Local |
| tpcdi 3 Polars DataFrame | 03cc0dcc@72428496e6, 6c8ab08f@e4ae4710ed, d3372f3c@c06b6002cc | Delta library default, measured as Snappy with deltalake 1.6.3; #5352 sets Zstandard. | Not needed: newer bundles exist |
| tpcdi 3 DataFusion DataFrame | 3bcd1ffa@c06b6002cc | Same | Not needed: newer bundles exist |
| tpch 0.01 Spark Parquet | cb65798f@47308160c1 | Source recorded as Snappy, 122,880 rows. Spark rewrites it into its own Parquet tables. | Needs Spark |
| tpch 0.1 Spark Parquet | eef2a93e@47308160c1 | Same | Needs Spark |
| tpch 1 Spark Parquet | 32e6b4ef@47308160c1 | Same | Needs Spark |
| tpch 0.01 Spark | 2fd3b12b@568aa383a6 | Spark wrote the tables with its own default codec, inferred to be Snappy. #5352 sets Zstandard (`_spark_helpers.py:31-48`). | Needs Spark |
| tpch 0.1 Spark | 6f8737a4@568aa383a6 | Same | Needs Spark |
| tpch 1 Spark | 7478c401@568aa383a6, cc60a6b0@47ee38575d | Same | Needs Spark |
| tpcds 1 Spark | 1d9231a1@9192dfa8a0, 5bc78a3d@568aa383a6 | Same | Needs Spark |
| tpcds 10 Spark | e9faf36f@eb4c96a7e3 | Same | Needs Spark |

**OBT note.** OBT writes Parquet by default.
- **From 2026-12-09:** the data hashes decode to `benchbox-datagen-0` with 122,880-row groups.
- **Earlier bundles:** DuckDB `COPY` with no codec or group size set (v0.5.1 `transformer.py:288`). DuckDB 2.0.1 gives Snappy and 122,880 rows; the versions used then were not measured.

### Load input only (12 cells)

| Cell | Bundles | Replay |
|---|---|---|
| tpcds_obt 0.01 Doris | 93ab6464@6923ab16fd, c2022935@d0358749a6, 0203cebd@795daaccbc | Local container |
| tpcds_obt 0.1 Doris | 9315b4c2@6923ab16fd, c18125e7@d0358749a6, 79f9f9a0@795daaccbc | Local container |
| tpcds_obt 0.01 DuckDB | 37e7cc9b@6923ab16fd, 53769ac5@795daaccbc | Local |
| tpcds_obt 0.1 DuckDB | 688df8f3@6923ab16fd, 8c92700d@795daaccbc | Local |
| tpcds_obt 1 DuckDB | 2a6932b1@e24c1c305d, b4cd9b9e@8f27bed5f5, 9409db48@795daaccbc | Local |
| tpcds_obt 0.01 LakeSail | a1896614@6923ab16fd, 07386ab2@795daaccbc | Local |
| tpcds_obt 0.1 LakeSail | 312e8b59@d0358749a6, b93c5816@795daaccbc | Local |
| tpcds_obt 1 ClickHouse Local | 836c988b@e24c1c305d, e8646728@8f27bed5f5, 26e2c5ec@795daaccbc | Local |
| tpcds_obt 1 BigQuery | 480ffcea@db2bb914de | Cloud |
| tpcds_obt 1 Databricks | d11b3297@db2bb914de | Cloud |
| tpcds_obt 1 Snowflake | d35974f6@db2bb914de | Cloud |
| tpch 0.01 LakeSail Parquet | bee07cb2@47308160c1 (Snappy recorded, 122,880 rows) | Local |

## Decimal loading in DataFrame runs

#5506 changed column types, not codec or row groups: DataFrame engines now load `DECIMAL` columns as decimals instead of
`float64`. That touches 72 DataFrame bundles in benchmarks whose schemas declare `DECIMAL`: tpch 42, tpcds 6, h2odb 6,
amplab 6, coffeeshop 5, read_primitives 4 and tpch_skew 3. They count as unaffected above, but a new run may differ.
