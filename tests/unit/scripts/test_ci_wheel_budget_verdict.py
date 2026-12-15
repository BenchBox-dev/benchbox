from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci_wheel_budget_verdict import main

pytestmark = [pytest.mark.unit, pytest.mark.fast]


HOST = "host_class: github-hosted ubuntu-latest x86_64\ncpu: AMD\ncpus: 4\n"


def row(wall: float, rss: list[float] | None = None, budget_wall: float = 30.0, scale: float = 10.0) -> dict:
    return {
        "scale": scale,
        "format": "tbl",
        "median_wall_s": wall,
        "runs_peak_rss_mib": rss or [100.0, 110.0, 120.0],
        "budget_wall_s": budget_wall,
        "budget_peak_rss_mib": 512.0,
        "met": wall <= budget_wall and max(rss or [100.0, 110.0, 120.0]) <= 512.0,
    }


def legacy_doc(wall: float | None, status: str = "ok", scale: str = "sf10") -> dict:
    return {"results": {scale: {"tpch": {"generate": {"status": status, "median_wall_s": wall}}}}}


def run(
    tmp_path: Path,
    rows: list[dict],
    legacy: dict | None,
    capsys: pytest.CaptureFixture[str],
    code: str | None = None,
    legacy_host: str = HOST,
) -> tuple[int, str]:
    (tmp_path / "tpch.json").write_text(json.dumps({"results": rows}))
    met = all(r["met"] for r in rows)
    (tmp_path / "status.tsv").write_text(f"tpch\t{code or ('0' if met else '1')}\n")
    legacy_path = tmp_path / "legacy" / "legacy.json"
    legacy_path.parent.mkdir(exist_ok=True)
    (tmp_path / "host.txt").write_text(HOST)
    (legacy_path.parent / "host.txt").write_text(legacy_host)
    if legacy is not None:
        legacy_path.write_text(json.dumps(legacy))
    argv = ["--results-dir", str(tmp_path), "--legacy", str(legacy_path), "--benchmarks", "tpch"]
    result = main([*argv, "--scales", "10", "--formats", "tbl"])
    return result, capsys.readouterr().out


def test_all_met_passes(tmp_path, capsys):
    code, out = run(tmp_path, [row(20.0)], None, capsys)
    assert code == 0
    assert "| tpch | 10 | tbl | 30 | 20 | missing | pass |" in out


def test_memory_miss_fails_even_when_faster_than_legacy(tmp_path, capsys):
    code, out = run(tmp_path, [row(20.0, rss=[100.0, 600.0, 100.0])], legacy_doc(100.0), capsys)
    assert code == 1
    assert "memory over budget" in out


def test_wall_only_miss_with_faster_native_passes_and_reports_comparison(tmp_path, capsys):
    code, out = run(tmp_path, [row(41.3)], legacy_doc(125.4), capsys)
    assert code == 0
    assert "| tpch | 10 | tbl | 30 | 41.3 | 125.4 | pass: wall time over budget, faster than legacy |" in out


@pytest.mark.parametrize("legacy_wall", [41.3, 40.0])
def test_wall_only_miss_not_faster_than_legacy_fails(tmp_path, capsys, legacy_wall):
    code, out = run(tmp_path, [row(41.3)], legacy_doc(legacy_wall), capsys)
    assert code == 1
    assert "not faster than legacy" in out


@pytest.mark.parametrize(
    "legacy",
    [None, legacy_doc(100.0, status="error"), legacy_doc(None), legacy_doc(100.0, scale="sf1")],
)
def test_wall_only_miss_without_usable_legacy_fails(tmp_path, capsys, legacy):
    code, out = run(tmp_path, [row(41.3)], legacy, capsys)
    assert code == 1
    assert "no legacy median" in out


def test_missing_native_results_fail(tmp_path, capsys):
    argv = [
        "--results-dir",
        str(tmp_path),
        "--legacy",
        str(tmp_path / "legacy" / "legacy.json"),
        "--benchmarks",
        "tpch",
    ]
    assert main([*argv, "--scales", "10", "--formats", "tbl"]) == 1
    assert "no results" in capsys.readouterr().out


def test_unmeasured_expected_cell_fails(tmp_path, capsys):
    (tmp_path / "tpch.json").write_text(json.dumps({"results": [row(20.0)]}))
    (tmp_path / "status.tsv").write_text("tpch\t0\n")
    argv = [
        "--results-dir",
        str(tmp_path),
        "--legacy",
        str(tmp_path / "legacy" / "legacy.json"),
        "--benchmarks",
        "tpch",
    ]
    assert main([*argv, "--scales", "1", "10", "--formats", "tbl"]) == 1
    assert "expected cell not measured" in capsys.readouterr().out


def test_abnormal_harness_exit_fails_even_with_passing_cells(tmp_path, capsys):
    code, out = run(tmp_path, [row(20.0)], None, capsys, code="139")
    assert code == 1
    assert "harness exited abnormally" in out


def test_legacy_from_a_different_runner_class_is_not_comparable(tmp_path, capsys):
    other = "host_class: github-hosted ubuntu-latest x86_64\ncpu: AMD\ncpus: 2\n"
    code, out = run(tmp_path, [row(41.3)], legacy_doc(125.4), capsys, legacy_host=other)
    assert code == 1
    assert "no legacy median" in out


def test_harness_pass_with_an_unmet_cell_fails(tmp_path, capsys):
    code, out = run(tmp_path, [row(41.3)], legacy_doc(125.4), capsys, code="0")
    assert code == 1
    assert "disagrees" in out


def test_cell_the_harness_marked_unmet_fails_when_budgets_look_met(tmp_path, capsys):
    unmet = row(20.0) | {"met": False}
    code, out = run(tmp_path, [unmet], None, capsys, code="1")
    assert code == 1
    assert "disagrees" in out


def test_legacy_from_a_different_cpu_model_is_not_comparable(tmp_path, capsys):
    other = "host_class: github-hosted ubuntu-latest x86_64\ncpu: Intel\ncpus: 4\n"
    code, out = run(tmp_path, [row(41.3)], legacy_doc(125.4), capsys, legacy_host=other)
    assert code == 1
    assert "no legacy median" in out
