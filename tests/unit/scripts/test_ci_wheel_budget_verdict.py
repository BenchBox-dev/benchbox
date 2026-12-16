from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci_wheel_budget_verdict import main

pytestmark = [pytest.mark.unit, pytest.mark.fast]

RSS = [100.0, 110.0, 120.0]


def row(wall: float, rss: list[float] | None = None, budget_wall: float = 30.0, scale: float = 10.0) -> dict:
    return {
        "scale": scale,
        "format": "tbl",
        "median_wall_s": wall,
        "runs_peak_rss_mib": rss or RSS,
        "budget_wall_s": budget_wall,
        "budget_peak_rss_mib": 512.0,
        "met": wall <= budget_wall and max(rss or RSS) <= 512.0,
    }


def verdict(tmp_path: Path, capsys, rows: list[dict], code: str | None = None, formats: str = "tbl"):
    (tmp_path / "tpch.json").write_text(json.dumps({"results": rows}))
    met = all(r["met"] for r in rows)
    (tmp_path / "status.tsv").write_text(f"tpch\t{code or ('0' if met else '1')}\n")
    argv = ["--results-dir", str(tmp_path), "--benchmarks", "tpch", "--scales", "10", "--formats", *formats.split()]
    return main(argv), capsys.readouterr().out


def test_all_met_passes(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(20.0)])
    assert code == 0
    assert "| tpch | 10 | tbl | 60 | 20 | pass |" in out


def test_wall_time_inside_the_linux_budget_passes_though_over_the_harness_budget(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(47.9)], code="1")
    assert code == 0
    assert "| tpch | 10 | tbl | 60 | 47.9 | pass |" in out


@pytest.mark.parametrize(
    "bad",
    [
        {"median_wall_s": float("nan")},
        {"median_wall_s": 0.0},
        {"median_wall_s": -1.0},
        {"runs_peak_rss_mib": [100.0, float("nan"), 120.0]},
        {"runs_peak_rss_mib": [float("inf")]},
        {"runs_peak_rss_mib": []},
    ],
)
def test_non_finite_or_non_positive_measurements_fail(tmp_path, capsys, bad):
    code, out = verdict(tmp_path, capsys, [row(20.0) | bad], code="0")
    assert code == 1
    assert "measurement not a positive finite number" in out


@pytest.mark.parametrize(("wall", "expected"), [(4.6, 0), (5.1, 1)])
def test_sf1_linux_budget_is_five_seconds(tmp_path, capsys, wall, expected):
    (tmp_path / "tpcds.json").write_text(json.dumps({"results": [row(wall, scale=1.0, budget_wall=3.0)]}))
    (tmp_path / "status.tsv").write_text("tpcds\t1\n")
    argv = ["--results-dir", str(tmp_path), "--benchmarks", "tpcds", "--scales", "1", "--formats", "tbl"]
    assert main(argv) == expected


def test_wall_time_over_the_linux_budget_fails(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(60.5)], code="1")
    assert code == 1
    assert "wall time over budget" in out


def test_parquet_keeps_its_tighter_linux_budget(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(45.0) | {"format": "parquet"}], code="1", formats="parquet")
    assert code == 1
    assert "wall time over budget" in out


def test_benchmark_without_a_linux_table_uses_the_harness_budget(tmp_path, capsys):
    (tmp_path / "ssb.json").write_text(json.dumps({"results": [row(41.3)]}))
    (tmp_path / "status.tsv").write_text("ssb\t1\n")
    argv = ["--results-dir", str(tmp_path), "--benchmarks", "ssb", "--scales", "10", "--formats", "tbl"]
    assert main(argv) == 1
    assert "wall time over budget" in capsys.readouterr().out


def test_memory_miss_fails(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(20.0, rss=[100.0, 600.0, 100.0])])
    assert code == 1
    assert "memory over budget" in out


def test_memory_miss_fails_alongside_a_wall_miss(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(41.3, rss=[100.0, 600.0, 100.0])])
    assert code == 1
    assert "memory over budget" in out


def test_missing_native_results_fail(tmp_path, capsys):
    code = main(["--results-dir", str(tmp_path), "--benchmarks", "tpch", "--scales", "10", "--formats", "tbl"])
    assert code == 1
    assert "no results" in capsys.readouterr().out


def test_unmeasured_expected_cell_fails(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(20.0)], formats="tbl parquet")
    assert code == 1
    assert "expected cell not measured" in out


def test_abnormal_harness_exit_fails_even_with_passing_cells(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(20.0)], code="139")
    assert code == 1
    assert "harness exited abnormally" in out
