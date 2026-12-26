# Organized data generation: certification results

BenchBox revision `d25c285cec96a0d0c2e6a1eca39dadf253f3a4bd`, `benchbox-datagen` 0.4.10 from PyPI. 44 cells, 44 pass.

"Plain" is Parquet as the library writes it by default. "Organized" is the same data sorted or clustered into bounded Parquet files. Each cell compares three matched runs of both. A cell passes when schema, rows, row order and file layout are right, and when the median organized time and the highest organized memory stay within twice the budget for plain output. Times and memory are for generation only.

`cells/` holds the full report of each cell: commands, host, wheel hash, settings and every sample. Host names and home directories are removed.

`first-round/` holds five Mac reports at scale factor 10 from an earlier revision. Validation used more memory than the machine allowed, so those runs were stopped before they finished and give no verdict. Validation now works within 3 GiB, and all 44 cells were then measured again from one revision.

To repeat a cell, run `python -m _project.scripts.measure_datagen_organized --help` from the revision above. Times depend on the machine: hosted Linux runners use different processors from run to run.

## Linux x86-64 (GitHub-hosted), scale factor 1

| Benchmark | Verdict | Plain, s | Organized, s | Limit, s | Ratio | Plain, MiB | Organized, MiB | Limit, MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| amplab | pass | 3.8 | 3.7 | 20 | 1.0 | 294 | 440 | 1024 |
| clickbench | pass | 5.9 | 3.3 | 12 | 0.6 | 326 | 635 | 1024 |
| coffeeshop | pass | 1.7 | 3.1 | 12 | 1.8 | 450 | 476 | 1024 |
| h2odb | pass | 7.9 | 7.4 | 12 | 0.9 | 245 | 497 | 1024 |
| joinorder_synthetic | pass | 1.8 | 2.9 | 20 | 1.6 | 370 | 448 | 1024 |
| ssb | pass | 1.9 | 3.6 | 12 | 1.9 | 540 | 467 | 1024 |
| tpcds | pass | 3.8 | 4.8 | 10 | 1.3 | 828 | 830 | 2048 |
| tpch | pass | 5.0 | 7.6 | 10 | 1.5 | 936 | 870 | 3072 |
| tpch_skew | pass | 4.2 | 7.8 | 20 | 1.9 | 902 | 812 | 3072 |
| tsbs_devops | pass | 2.9 | 3.8 | 12 | 1.3 | 518 | 541 | 1024 |
| vector_search | pass | 3.4 | 2.1 | 16 | 0.6 | 345 | 786 | 1024 |

## Linux x86-64 (GitHub-hosted), scale factor 10

| Benchmark | Verdict | Plain, s | Organized, s | Limit, s | Ratio | Plain, MiB | Organized, MiB | Limit, MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| amplab | pass | 30.5 | 32.4 | 200 | 1.1 | 303 | 579 | 2048 |
| clickbench | pass | 62.8 | 31.7 | 120 | 0.5 | 347 | 874 | 2048 |
| coffeeshop | pass | 8.9 | 20.9 | 120 | 2.4 | 510 | 782 | 2048 |
| h2odb | pass | 60.9 | 61.1 | 120 | 1.0 | 277 | 802 | 2048 |
| joinorder_synthetic | pass | 15.6 | 29.3 | 200 | 1.9 | 428 | 557 | 2048 |
| ssb | pass | 12.2 | 27.8 | 120 | 2.3 | 616 | 689 | 2048 |
| tpcds | pass | 43.4 | 60.3 | 80 | 1.4 | 929 | 1028 | 4096 |
| tpch | pass | 27.6 | 51.3 | 80 | 1.9 | 1104 | 1223 | 4096 |
| tpch_skew | pass | 45.3 | 103.3 | 200 | 2.3 | 1073 | 1085 | 4096 |
| tsbs_devops | pass | 18.1 | 26.8 | 120 | 1.5 | 579 | 576 | 2048 |
| vector_search | pass | 36.3 | 42.0 | 160 | 1.2 | 352 | 903 | 2048 |

## Apple silicon Mac, scale factor 1

| Benchmark | Verdict | Plain, s | Organized, s | Limit, s | Ratio | Plain, MiB | Organized, MiB | Limit, MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| amplab | pass | 2.2 | 1.8 | 20 | 0.8 | 284 | 456 | 1024 |
| clickbench | pass | 1.8 | 1.0 | 12 | 0.6 | 338 | 677 | 1024 |
| coffeeshop | pass | 0.6 | 1.1 | 12 | 1.9 | 493 | 508 | 1024 |
| h2odb | pass | 4.1 | 2.2 | 12 | 0.5 | 244 | 611 | 1024 |
| joinorder_synthetic | pass | 0.8 | 1.2 | 20 | 1.4 | 400 | 453 | 1024 |
| ssb | pass | 0.8 | 1.3 | 12 | 1.6 | 604 | 529 | 1024 |
| tpcds | pass | 1.9 | 2.2 | 8 | 1.1 | 935 | 920 | 2048 |
| tpch | pass | 2.0 | 2.5 | 8 | 1.3 | 1130 | 1083 | 3072 |
| tpch_skew | pass | 2.3 | 3.8 | 20 | 1.7 | 1181 | 1174 | 3072 |
| tsbs_devops | pass | 0.9 | 1.2 | 12 | 1.4 | 577 | 577 | 1024 |
| vector_search | pass | 2.3 | 1.3 | 12 | 0.6 | 342 | 719 | 1024 |

## Apple silicon Mac, scale factor 10

| Benchmark | Verdict | Plain, s | Organized, s | Limit, s | Ratio | Plain, MiB | Organized, MiB | Limit, MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| amplab | pass | 19.5 | 14.8 | 200 | 0.8 | 360 | 631 | 2048 |
| clickbench | pass | 17.4 | 9.0 | 120 | 0.5 | 371 | 1060 | 2048 |
| coffeeshop | pass | 3.7 | 9.4 | 120 | 2.6 | 536 | 865 | 2048 |
| h2odb | pass | 41.8 | 25.0 | 120 | 0.6 | 282 | 969 | 2048 |
| joinorder_synthetic | pass | 6.2 | 11.3 | 200 | 1.8 | 440 | 596 | 2048 |
| ssb | pass | 5.8 | 10.9 | 120 | 1.9 | 672 | 926 | 2048 |
| tpcds | pass | 12.6 | 15.9 | 80 | 1.3 | 1103 | 1218 | 4096 |
| tpch | pass | 9.9 | 18.6 | 80 | 1.9 | 1328 | 1623 | 4096 |
| tpch_skew | pass | 12.8 | 33.5 | 200 | 2.6 | 1298 | 1352 | 4096 |
| tsbs_devops | pass | 6.7 | 11.6 | 120 | 1.7 | 625 | 675 | 2048 |
| vector_search | pass | 23.1 | 12.5 | 120 | 0.5 | 340 | 884 | 2048 |

## Wheels

- Linux x86-64 (GitHub-hosted): `benchbox_datagen-0.4.10-cp311-abi3-manylinux_2_28_x86_64.whl`, SHA-256 `729f236b70160f96d0c11dfb52c7df83b7ed28bfd7cc705d5dc78ec006440b3e`
- Apple silicon Mac: `benchbox_datagen-0.4.10-cp311-abi3-macosx_11_0_arm64.whl`, SHA-256 `b85c32e4a36197a7e25a231a53727ae541e0b7d9781d74c8b39cb9957be5d621`
