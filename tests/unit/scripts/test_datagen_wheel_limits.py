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

REPLAY = Path(__file__).resolve().parents[2] / "fixtures" / "datagen_budgets" / "wheel_run_51922894131.json"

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


def failed_rows(out: str) -> list[tuple[str, str, str]]:
    rows = [[part.strip() for part in line.split("|")[1:-1]] for line in out.splitlines()[2:]]
    return [(row[0], row[1], row[2]) for row in rows if row[-1] != "pass"]


def test_replayed_benchmark_rows_fail_only_vector_search_sf10_text(tmp_path, capsys):
    rows = json.loads(REPLAY.read_text(encoding="utf-8"))["benchmarks"]
    assert len(rows) == 11
    code = judge_rows(tmp_path, rows)
    assert code == 1
    assert failed_rows(capsys.readouterr().out) == [("vector_search", "10", "tbl")]


def test_replayed_option_rows_fail_only_vector_search_sf10_text(tmp_path, monkeypatch):
    monkeypatch.setattr(options, "budget_table", functools.partial(options.budget_table, system="linux"))
    monkeypatch.setattr(options, "estimate_bytes", lambda *args: 0)
    args = argparse.Namespace(workdir=str(tmp_path), disk_floor_gib=0.0, runs=1, threads="default")
    failed = []
    for case, benchmark, scale, fmt, wall, rss in json.loads(REPLAY.read_text(encoding="utf-8"))["options"]:
        run = {"wall_s": wall, "peak_rss_mib": rss, "bytes": 1, "rows": 1}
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
