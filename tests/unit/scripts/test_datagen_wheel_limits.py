from __future__ import annotations

import argparse
import functools
import json
from pathlib import Path

import pytest

from _project.scripts import measure_datagen_wheel_options as options
from scripts.ci_wheel_budget_verdict import main
from scripts.datagen_wheel_limits import CELLS, LINUX, MAC, PLAIN_LIMITS

pytestmark = [pytest.mark.unit, pytest.mark.medium]

RUN_51922894131_BENCHMARK_ROWS = """
amplab 1.0 tbl 1.166 119.4 8.0 512
amplab 1.0 parquet 1.217 280.3 10.0 512
amplab 10.0 tbl 12.51 111.2 80.0 1024
amplab 10.0 parquet 10.227 739.4 100.0 1024
clickbench 1.0 tbl 1.185 86.1 5.0 512
clickbench 1.0 parquet 1.173 333.9 6.0 768
clickbench 10.0 tbl 11.834 86.6 50.0 1024
clickbench 10.0 parquet 10.798 406.0 60.0 1024
coffeeshop 1.0 tbl 1.313 125.0 5.0 512
coffeeshop 1.0 parquet 1.368 269.5 6.0 512
coffeeshop 10.0 tbl 17.512 173.0 50.0 1024
coffeeshop 10.0 parquet 12.641 326.1 60.0 1024
h2odb 1.0 tbl 3.795 99.2 5.0 512
h2odb 1.0 parquet 2.585 290.8 6.0 512
h2odb 10.0 tbl 37.961 95.0 50.0 1024
h2odb 10.0 parquet 24.866 385.7 60.0 1024
joinorder_synthetic 1.0 tbl 0.745 95.9 8.0 512
joinorder_synthetic 1.0 parquet 1.487 172.3 10.0 512
joinorder_synthetic 10.0 tbl 7.807 134.2 80.0 1024
joinorder_synthetic 10.0 parquet 14.946 222.0 100.0 1024
ssb 1.0 tbl 0.848 165.0 5.0 512
ssb 1.0 parquet 1.407 314.4 6.0 512
ssb 10.0 tbl 10.609 247.0 50.0 1024
ssb 10.0 parquet 14.023 391.5 60.0 1024
tpcds 1.0 tbl 4.631 90.3 3.0 1024
tpcds 1.0 parquet 3.923 481.8 4.0 1024
tpcds 10.0 tbl 43.207 102.9 30.0 2048
tpcds 10.0 parquet 34.222 627.8 40.0 2048
tpch 1.0 tbl 3.6 448.1 3.0 1536
tpch 1.0 parquet 3.536 704.5 4.0 1536
tpch 10.0 tbl 24.116 460.0 30.0 2048
tpch 10.0 parquet 25.543 899.9 40.0 2048
tpch_skew 1.0 tbl 4.856 495.9 3.0 1536
tpch_skew 1.0 parquet 4.703 650.4 4.0 1536
tpch_skew 10.0 tbl 37.623 532.6 30.0 2048
tpch_skew 10.0 parquet 36.216 814.3 40.0 2048
tsbs_devops 1.0 tbl 1.827 137.8 5.0 512
tsbs_devops 1.0 parquet 1.952 260.2 6.0 512
tsbs_devops 10.0 tbl 22.923 224.2 50.0 1024
tsbs_devops 10.0 parquet 18.714 323.6 60.0 1024
vector_search 1.0 tbl 9.975 219.9 5.0 512
vector_search 1.0 parquet 1.436 555.1 6.0 768
vector_search 10.0 tbl 98.862 222.0 50.0 1024
vector_search 10.0 parquet 12.49 665.0 60.0 1024
"""

RUN_51922894131_OPTION_ROWS = """
flightdata flightdata 1.0 tbl 20.956 90.3
flightdata flightdata 1.0 parquet 6.479 183.9
flightdata flightdata 10.0 tbl 167.837 91.2
flightdata flightdata 10.0 parquet 51.411 261.8
nyctaxi nyctaxi 1.0 tbl 3.234 103.4
nyctaxi nyctaxi 1.0 parquet 1.937 162.2
nyctaxi nyctaxi 10.0 tbl 33.268 118.3
nyctaxi nyctaxi 10.0 parquet 18.044 191.1
vector_search:dimensions=1 vector_search 1.0 tbl 5.722 30.6
vector_search:dimensions=1 vector_search 1.0 parquet 3.404 111.9
vector_search:dimensions=1 vector_search 10.0 tbl 63.855 31.1
vector_search:dimensions=1 vector_search 10.0 parquet 33.569 149.9
vector_search:dimensions=2 vector_search 1.0 tbl 5.158 33.2
vector_search:dimensions=2 vector_search 1.0 parquet 3.26 144.5
vector_search:dimensions=2 vector_search 10.0 tbl 58.783 33.2
vector_search:dimensions=2 vector_search 10.0 parquet 32.326 190.1
vector_search:dimensions=7 vector_search 1.0 tbl 7.367 39.8
vector_search:dimensions=7 vector_search 1.0 parquet 2.596 174.1
vector_search:dimensions=7 vector_search 10.0 tbl 76.955 41.2
vector_search:dimensions=7 vector_search 10.0 parquet 24.709 201.6
vector_search:dimensions=128 vector_search 1.0 tbl 9.954 220.2
vector_search:dimensions=128 vector_search 1.0 parquet 1.425 536.3
vector_search:dimensions=128 vector_search 10.0 tbl 98.931 224.1
vector_search:dimensions=128 vector_search 10.0 parquet 12.272 626.0
vector_search:dimensions=1536 vector_search 1.0 tbl 9.733 222.4
vector_search:dimensions=1536 vector_search 1.0 parquet 1.236 546.2
vector_search:dimensions=1536 vector_search 10.0 tbl 97.804 225.4
vector_search:dimensions=1536 vector_search 10.0 parquet 11.26 687.6
"""

DECISION_RECORD = """
tpch                macos-arm64    3  4  30  40   1536 1536 2048 2048
tpch                linux-x86_64   5  5  60  40   1536 1536 2048 2048
tpcds               macos-arm64    3  4  30  40   1024 1024 2048 2048
tpcds               linux-x86_64   5  5  60  40   1024 1024 2048 2048
ssb                 both           5  6  50  60    512  512 1024 1024
h2odb               both           5  6  50  60    512  512 1024 1024
tsbs_devops         both           5  6  50  60    512  512 1024 1024
clickbench          both           5  6  50  60    512  512 1024 1024
coffeeshop          both           5  6  50  60    512  512 1024 1024
nyctaxi             both           5  6  50  60    512  512 1024 1024
vector_search       macos-arm64    5  6  50  60    512  768 1024 1024
vector_search       linux-x86_64  10  8  95  80    512  768 1024 1024
tpch_skew           both           8 10  80 100   1536 1536 2048 2048
amplab              both           8 10  80 100    512  512 1024 1024
joinorder_synthetic both           8 10  80 100    512  512 1024 1024
flightdata          both          45 60 450 600    768  768 1024 1024
"""


def test_plain_limits_equal_the_decision_record():
    expected: dict = {}
    for benchmark, host, *numbers in (line.split() for line in DECISION_RECORD.strip().splitlines()):
        cells = {cell: (float(numbers[i]), int(numbers[i + 4])) for i, cell in enumerate(CELLS)}
        for name in (MAC, LINUX) if host == "both" else (host,):
            expected.setdefault(benchmark, {})[name] = cells
    assert expected == PLAIN_LIMITS


def judge_rows(tmp_path: Path, rows: dict[str, list[list]], harness_budget=(0.001, 100000)) -> int:
    for benchmark, cells in rows.items():
        results = [
            {
                "scale": scale,
                "format": fmt,
                "median_wall_s": wall,
                "runs_peak_rss_mib": [rss],
                "budget_wall_s": recorded[0] if recorded else harness_budget[0],
                "budget_peak_rss_mib": recorded[1] if recorded else harness_budget[1],
            }
            for scale, fmt, wall, rss, *recorded in cells
        ]
        (tmp_path / f"{benchmark}.json").write_text(json.dumps({"results": results}))
    (tmp_path / "status.tsv").write_text("".join(f"{benchmark}\t1\n" for benchmark in rows))
    scales = sorted({str(cell[0]) for cells in rows.values() for cell in cells})
    argv = ["--results-dir", str(tmp_path), "--benchmarks", *rows, "--scales", *scales, "--formats"]
    return main([*argv, *sorted({cell[1] for cells in rows.values() for cell in cells})])


def replayed_benchmarks() -> dict[str, list[list]]:
    rows: dict[str, list[list]] = {}
    for benchmark, scale, fmt, *numbers in (
        line.split() for line in RUN_51922894131_BENCHMARK_ROWS.split("\n") if line
    ):
        rows.setdefault(benchmark, []).append([float(scale), fmt, *map(float, numbers)])
    return rows


def failed_rows(out: str) -> list[tuple[str, str, str]]:
    rows = [[part.strip() for part in line.split("|")[1:-1]] for line in out.splitlines()[2:]]
    return [(row[0], row[1], row[2]) for row in rows if row[-1] != "pass"]


def test_replayed_benchmark_rows_fail_only_vector_search_sf10_text(tmp_path, capsys):
    rows = replayed_benchmarks()
    assert len(rows) == 11
    code = judge_rows(tmp_path, rows)
    assert code == 1
    assert failed_rows(capsys.readouterr().out) == [("vector_search", "10", "tbl")]


def test_replayed_option_rows_fail_only_vector_search_sf10_text(tmp_path, monkeypatch):
    monkeypatch.setattr(options, "budget_table", functools.partial(options.budget_table, system="linux"))
    monkeypatch.setattr(options, "estimate_bytes", lambda *args: 0)
    args = argparse.Namespace(workdir=str(tmp_path), disk_floor_gib=0.0, runs=1, threads="default")
    failed = []
    for case, benchmark, *cell_key, wall, rss in (
        line.split() for line in RUN_51922894131_OPTION_ROWS.split("\n") if line
    ):
        scale, fmt = float(cell_key[0]), cell_key[1]
        run = {"wall_s": float(wall), "peak_rss_mib": float(rss), "bytes": 1, "rows": 1}
        monkeypatch.setattr(options, "run_child", lambda *_, run=run: run)
        cell = options.measure_cell(case, benchmark, None, scale, fmt, args)
        if not (cell["wall_met"] and cell["rss_met"]):
            failed.append((case, scale, fmt))
    assert failed == [("vector_search:dimensions=128", 10.0, "tbl"), ("vector_search:dimensions=1536", 10.0, "tbl")]


@pytest.mark.parametrize(("rss", "expected"), [(512.0, 0), (600.0, 1)])
def test_clickbench_sf1_parquet_is_held_to_512_mib_whatever_the_harness_allows(tmp_path, capsys, rss, expected):
    code = judge_rows(tmp_path, {"clickbench": [[1.0, "parquet", 1.0, rss]]}, harness_budget=(100.0, 768))
    assert code == expected
    assert ("memory over budget" in capsys.readouterr().out) == bool(expected)


@pytest.mark.parametrize(
    ("family", "scale", "fmt"),
    [("not_a_benchmark", 1.0, "tbl"), ("ssb", 0.5, "tbl"), ("ssb", 1.0, "delta")],
)
def test_a_row_without_an_approved_limit_fails(tmp_path, capsys, family, scale, fmt):
    code = judge_rows(tmp_path, {family: [[scale, fmt, 0.1, 1.0]]}, harness_budget=(100.0, 100000))
    assert code == 1
    assert "no approved limit" in capsys.readouterr().out


def test_an_option_row_without_an_approved_limit_is_refused():
    with pytest.raises(KeyError):
        options.budget_table("not_a_benchmark", "linux")
