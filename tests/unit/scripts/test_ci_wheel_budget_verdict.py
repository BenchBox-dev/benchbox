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
    assert "| tpch | 10 | tbl | 30 | 20 | pass |" in out


def test_wall_only_miss_is_reported_without_failing(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(41.3)])
    assert code == 0
    assert "| tpch | 10 | tbl | 30 | 41.3 | report: wall time over budget" in out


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


def test_harness_pass_with_an_unmet_cell_fails(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(41.3)], code="0")
    assert code == 1
    assert "disagrees" in out


def test_cell_the_harness_marked_unmet_fails_when_budgets_look_met(tmp_path, capsys):
    code, out = verdict(tmp_path, capsys, [row(20.0) | {"met": False}], code="1")
    assert code == 1
    assert "disagrees" in out
