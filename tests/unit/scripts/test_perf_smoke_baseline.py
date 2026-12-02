from __future__ import annotations

import argparse
import importlib.util
import json
import re
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.cli.exit_codes import ExitCode

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
BASELINES = ROOT / "_project" / "baselines" / "perf_smoke_duckdb_tpch_001"
WORKFLOWS = (ROOT / ".github" / "workflows" / "nightly-v2.yml",)


def _load():
    spec = importlib.util.spec_from_file_location("perf_smoke_baseline", ROOT / "scripts/perf_smoke_baseline.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


baseline_tool = _load()


def _result(
    timestamp: str,
    values: dict[str, list[float]],
    *,
    reverse: bool = False,
    cpu: str = "cpu-a",
    total: float = 100.0,
    timing_method: int | None = 2,
) -> dict[str, Any]:
    entries = []
    for query_id, samples in values.items():
        entries.append(
            {"id": query_id, "iter": 0, "ms": samples[0], "run_type": "warmup", "status": "SUCCESS", "rows": 1}
        )
    for iteration in (1, 2):
        for query_id, samples in values.items():
            entries.append(
                {
                    "id": query_id,
                    "iter": iteration,
                    "ms": samples[iteration],
                    "run_type": "measurement",
                    "status": "SUCCESS",
                    "rows": 1,
                }
            )
    if reverse:
        entries.reverse()
    run: dict[str, Any] = {"id": timestamp, "query_time_ms": 0}
    if timing_method is not None:
        run["timing_method"] = timing_method
    return {
        "execution": {"timestamp": timestamp},
        "queries": entries,
        "run": run,
        "summary": {"timing": {"total_ms": total}},
        "environment": {"cpu_model": cpu, "cpu_count": 4, "os": "Linux"},
        "platform": {"version": "1.5.5"},
    }


def _results(spread: float = 2.0, *, count: int = 5, cpu: str = "cpu-a", total: float = 100.0) -> list[dict[str, Any]]:
    results = []
    for index in range(count):
        offset = spread * index / 4
        results.append(
            _result(
                f"2026-10-0{index + 1}T00:00:00",
                {"1": [10.0 + offset, 10.0 + offset, 10.0 + offset], "2": [20.0, 20.0 + offset, 20.0 - offset]},
                reverse=index % 2 == 1,
                cpu=cpu,
                total=total,
            )
        )
    return results


def test_every_entry_is_the_median_of_the_same_entry_across_results() -> None:
    merged = baseline_tool.median_result(_results())

    by_key = {(entry["id"], entry["run_type"], entry["iter"]): entry["ms"] for entry in merged["queries"]}
    assert by_key[("1", "measurement", 1)] == 11.0
    assert by_key[("2", "measurement", 1)] == 21.0
    assert by_key[("2", "measurement", 2)] == 19.0


def test_summary_timing_is_recomputed_from_the_measured_entries() -> None:
    merged = baseline_tool.median_result(_results())

    measured = [entry["ms"] for entry in merged["queries"] if entry["run_type"] == "measurement"]
    timing = merged["summary"]["timing"]
    assert timing["total_ms"] == round(sum(measured), 1)
    assert timing["avg_ms"] == round(statistics.mean(measured), 1)
    assert timing["min_ms"] == min(measured)
    assert timing["max_ms"] == max(measured)
    assert merged["run"]["query_time_ms"] == round(sum(measured))


def test_other_fields_come_from_the_newest_result() -> None:
    merged = baseline_tool.median_result(_results())

    assert merged["execution"]["timestamp"] == "2026-10-05T00:00:00"


def test_sources_are_not_modified() -> None:
    results = _results()
    snapshot = json.dumps(results, sort_keys=True)

    baseline_tool.median_result(results)

    assert json.dumps(results, sort_keys=True) == snapshot


def test_fewer_than_five_results_are_refused() -> None:
    with pytest.raises(baseline_tool.BaselineError, match="at least 5"):
        baseline_tool.median_result(_results()[:4])


def test_results_with_different_queries_are_refused() -> None:
    results = _results()
    results[2]["queries"].pop()

    with pytest.raises(baseline_tool.BaselineError, match="different queries"):
        baseline_tool.median_result(results)


def test_a_failed_query_in_a_source_is_refused() -> None:
    results = _results()
    results[1]["queries"][0]["status"] = "FAILED"

    with pytest.raises(baseline_tool.BaselineError, match="failed query"):
        baseline_tool.median_result(results)


def test_spread_is_measured_on_the_last_value_recorded_for_each_query() -> None:
    spread, query = baseline_tool.largest_spread_ms(_results(spread=8.0))

    assert spread == pytest.approx(8.0)
    assert query in {"1", "2"}


@pytest.mark.parametrize(
    ("spread", "floor"),
    [(0.0, 5), (3.9, 5), (4.0, 5), (4.1, 6), (5.4, 7), (8.0, 10), (11.0, 14), (12.0, 15), (40.0, 15)],
)
def test_floor_is_flat_until_the_spread_passes_four_milliseconds(spread: float, floor: int) -> None:
    assert baseline_tool.regression_floor_ms(spread) == floor


def test_mixed_timing_methods_are_refused() -> None:
    results = _results()
    results[3]["run"]["timing_method"] = 1

    with pytest.raises(baseline_tool.BaselineError, match="mix timing methods"):
        baseline_tool.median_result(results)


def test_a_result_without_a_timing_method_is_refused() -> None:
    results = _results()
    del results[2]["run"]["timing_method"]

    with pytest.raises(baseline_tool.BaselineError, match="no run.timing_method"):
        baseline_tool.median_result(results)


def test_the_baseline_records_the_effective_timing_method() -> None:
    assert baseline_tool.median_result(_results())["run"]["timing_method"] == 2


def _write_sources(tmp_path: Path, results: list[dict[str, Any]]) -> list[str]:
    arguments = []
    for index, result in enumerate(results):
        path = tmp_path / f"result-{index}.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        arguments.append(f"{9000 + index}={path}")
    return arguments


def _build(tmp_path: Path, results: list[dict[str, Any]], *extra: str) -> int:
    return baseline_tool.main([*_write_sources(tmp_path, results), "--output-dir", str(tmp_path / "out"), *extra])


@pytest.mark.parametrize("cpu_model", [None, "", "   "])
def test_a_source_without_a_cpu_model_is_refused(tmp_path: Path, cpu_model: str | None) -> None:
    results = _results()
    results[0]["environment"]["cpu_model"] = cpu_model

    assert _build(tmp_path, results) == 2
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").glob("*.json"))


def test_a_night_without_a_cpu_model_selects_no_baseline(tmp_path: Path) -> None:
    night = _results(count=1)[0]
    night["environment"].pop("cpu_model", None)
    (tmp_path / "unknown.json").write_text("{}", encoding="utf-8")

    assert baseline_tool.select_baseline(night, tmp_path) == (None, "unrecorded")


def _dated(results: list[dict[str, Any]], day: int) -> list[dict[str, Any]]:
    for index, result in enumerate(results):
        result["execution"]["timestamp"] = f"2026-12-{day:02d}T0{index}:00:00"
    return results


def test_every_model_with_enough_results_gets_its_own_baseline(tmp_path: Path) -> None:
    fast = _results(spread=5.4, cpu="Fast CPU", total=400.0)
    slow = _results(spread=2.0, cpu="Slow  CPU", total=550.0)
    for result in slow:
        for entry in result["queries"]:
            entry["ms"] += 100.0

    assert _build(tmp_path, fast + slow + _results(count=2, cpu="Rare CPU")) == 0

    out = tmp_path / "out"
    assert sorted(path.name for path in out.iterdir()) == [
        "fast-cpu.json",
        "fast-cpu.sources.json",
        "slow-cpu.json",
        "slow-cpu.sources.json",
    ]
    record = json.loads((out / "fast-cpu.sources.json").read_text(encoding="utf-8"))
    assert record["baseline_cpu_model"] == "Fast CPU"
    assert record["timing_method"] == 2
    assert record["regression_floor"]["floor_ms"] == 7
    assert {run["cpu_model"] for run in record["source_runs"]} == {"Fast CPU"}
    assert len(record["source_runs"]) == 5
    slow_record = json.loads((out / "slow-cpu.sources.json").read_text(encoding="utf-8"))
    assert slow_record["regression_floor"]["floor_ms"] == 5
    assert json.loads((out / "slow-cpu.json").read_text(encoding="utf-8"))["queries"][0]["ms"] > 100.0


def test_a_model_with_too_few_results_gets_no_baseline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _build(tmp_path, _results(cpu="Fast CPU") + _results(count=4, cpu="Rare CPU")) == 0

    assert not (tmp_path / "out" / "rare-cpu.json").exists()
    assert "skipped 'rare cpu': 4 results" in capsys.readouterr().out


def test_no_model_with_enough_results_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _build(tmp_path, _results(count=3, cpu="A") + _results(count=3, cpu="B")) == 2

    assert "no CPU model has 5" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_since_excludes_earlier_results(tmp_path: Path) -> None:
    early = _dated(_results(cpu="Fast CPU"), 1)
    late = _dated(_results(cpu="Fast CPU"), 2)
    mixed = early[:3] + late[:2]

    assert _build(tmp_path, mixed, "--since", "2026-12-01T23:59Z") == 2
    assert not (tmp_path / "out").exists()

    assert _build(tmp_path, early + late, "--since", "2026-12-01T23:59Z") == 0
    record = json.loads((tmp_path / "out" / "fast-cpu.sources.json").read_text(encoding="utf-8"))
    assert record["since"] == "2026-12-01T23:59Z"
    assert {run["benchbox_timestamp"][:10] for run in record["source_runs"]} == {"2026-12-02"}


def test_since_accepts_a_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(baseline_tool, "_commit_time", lambda ref: "2026-12-01T23:59:00+00:00")

    assert baseline_tool.parse_since("3a7da43a9d") == baseline_tool.parse_since("2026-12-01T23:59Z")


def test_since_refuses_an_unknown_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(baseline_tool, "_commit_time", lambda ref: None)

    with pytest.raises(baseline_tool.BaselineError, match="neither an ISO timestamp"):
        baseline_tool.parse_since("nonsense")


def test_timing_method_mismatch_within_a_model_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    results = _results(cpu="Fast CPU")
    results[0]["run"]["timing_method"] = 1

    assert _build(tmp_path, results) == 2
    assert "mix timing methods" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_a_result_without_a_timing_method_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    results = _results(cpu="Fast CPU")
    del results[0]["run"]["timing_method"]

    assert _build(tmp_path, results) == 2
    assert "records no run.timing_method" in capsys.readouterr().err


def test_cpu_model_restricts_the_build(tmp_path: Path) -> None:
    assert _build(tmp_path, _results(cpu="Fast CPU") + _results(cpu="Slow CPU"), "--cpu-model", "slow  cpu") == 0

    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == ["slow-cpu.json", "slow-cpu.sources.json"]


def test_main_reports_a_bad_source_argument(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert baseline_tool.main(["not-a-pair", "--output-dir", str(tmp_path / "out")]) == 2
    assert "RUN_ID=PATH" in capsys.readouterr().err


def _select(tmp_path: Path, current_cpu: str, baselines_cpus: list[str]) -> tuple[int, str]:
    baselines = tmp_path / "baselines"
    baselines.mkdir(exist_ok=True)
    for cpu in baselines_cpus:
        (baselines / f"{baseline_tool.cpu_slug(cpu)}.json").write_text("{}", encoding="utf-8")
    current = tmp_path / "current.json"
    current.write_text(json.dumps(_results(count=1, cpu=current_cpu)[0]), encoding="utf-8")
    summary = tmp_path / "summary.md"
    code = baseline_tool.main(
        ["--select-for", str(current), "--baselines-dir", str(baselines), "--summary", str(summary)]
    )
    return code, summary.read_text(encoding="utf-8")


def test_the_runners_own_baseline_is_selected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, summary = _select(tmp_path, "Slow  CPU", ["Fast CPU", "Slow CPU"])

    assert code == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "baselines" / "slow-cpu.json")
    assert "compares against the baseline for CPU model `slow cpu`" in summary


def test_a_model_without_a_baseline_is_neutral_even_when_other_models_have_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, summary = _select(tmp_path, "Other CPU", ["Fast CPU", "Slow CPU"])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == ""
    assert "**neutral**" in summary
    assert "`other cpu`" in summary


def _select_with_no_baselines(tmp_path: Path, today: datetime) -> tuple[int, str]:
    current = tmp_path / "current.json"
    current.write_text(json.dumps(_results(count=1, cpu="Any CPU")[0]), encoding="utf-8")
    summary = tmp_path / "summary.md"
    args = argparse.Namespace(select_for=current, baselines_dir=tmp_path / "empty", summary=summary)
    return baseline_tool._select_main(args, today=today), summary.read_text(encoding="utf-8")


def test_no_committed_baseline_is_neutral_before_the_first_baseline_deadline(tmp_path: Path) -> None:
    before = baseline_tool.FIRST_BASELINE_DEADLINE - timedelta(days=1)
    code, summary = _select_with_no_baselines(tmp_path, before)

    assert code == 0
    assert "**neutral**" in summary


def test_no_committed_baseline_fails_once_the_first_baseline_deadline_passes(tmp_path: Path) -> None:
    code, summary = _select_with_no_baselines(tmp_path, baseline_tool.FIRST_BASELINE_DEADLINE)

    assert code == 1
    assert "**failed**" in summary
    assert "Refreshing the baselines" in summary


def test_an_unreadable_current_result_is_an_error(tmp_path: Path) -> None:
    code = baseline_tool.main(
        [
            "--select-for",
            str(tmp_path / "missing.json"),
            "--baselines-dir",
            str(tmp_path),
            "--summary",
            str(tmp_path / "s"),
        ]
    )

    assert code == 2


def _committed(suffix: str) -> set[str]:
    return {path.name.removesuffix(suffix) for path in BASELINES.glob(f"*{suffix}")}


def test_committed_baselines_and_sources_records_come_in_pairs() -> None:
    sources = _committed(".sources.json")
    baselines = _committed(".json") - {f"{name}.sources" for name in sources}

    assert baselines == sources


def test_committed_baselines_are_built_from_enough_runs_of_their_own_model() -> None:
    floors = set()
    for slug in sorted(_committed(".sources.json")):
        record = json.loads((BASELINES / f"{slug}.sources.json").read_text(encoding="utf-8"))
        document = json.loads((BASELINES / f"{slug}.json").read_text(encoding="utf-8"))

        assert len(record["source_runs"]) >= baseline_tool.MIN_SOURCE_RESULTS, slug
        assert {run["cpu_model"] for run in record["source_runs"]} == {record["baseline_cpu_model"]}, slug
        assert baseline_tool.cpu_slug(record["baseline_cpu_model"]) == slug
        assert document["run"]["timing_method"] == record["timing_method"], slug
        assert record["since"], slug
        assert len({run["workflow_run_id"] for run in record["source_runs"]}) == len(record["source_runs"]), slug
        assert document["queries"], slug
        floors.add(record["regression_floor"]["floor_ms"])
    assert floors <= {_workflow_query_floor()}


def _workflow_query_floor() -> int:
    used = {
        int(value)
        for workflow in WORKFLOWS
        for value in re.findall(r"--min-regression-delta (\d+)ms", workflow.read_text(encoding="utf-8"))
    }
    assert len(used) == 1
    return used.pop()


def test_the_workflow_floor_is_the_builders_flat_floor() -> None:
    assert _workflow_query_floor() == baseline_tool.FLAT_FLOOR_MS == baseline_tool.regression_floor_ms(0.0)


FIXTURE = ROOT / "tests" / "fixtures" / "ci_perf_example" / "baseline.json"
GATE_OPTIONS = [
    "--fail-on-regression",
    "10%",
    "--min-regression-delta",
    "5ms",
    "--min-aggregate-regression-delta",
    "31ms",
]


def _night(cpu: str, scale: float, day: int = 2) -> dict[str, Any]:
    night = json.loads(FIXTURE.read_text(encoding="utf-8"))
    night["environment"] = {"cpu_model": cpu}
    night["platform"] = {"version": "1.5.5"}
    night["execution"] = {"timestamp": f"2026-12-{day:02d}T00:00:00"}
    night["run"]["timing_method"] = 2
    for entry in night["queries"]:
        entry["ms"] = round(entry["ms"] * scale, 1)
    night["summary"]["timing"]["total_ms"] = round(
        sum(entry["ms"] for entry in night["queries"] if entry["run_type"] != "warmup"), 1
    )
    return night


def _gate(tmp_path: Path, night: dict[str, Any]) -> int | None:
    current = tmp_path / "current.json"
    current.write_text(json.dumps(night), encoding="utf-8")
    assert baseline_tool.main(["--select-for", str(current), "--baselines-dir", str(tmp_path / "out")]) == 0
    selected, _ = baseline_tool.select_baseline(night, tmp_path / "out")
    if selected is None:
        return None
    result = CliRunner().invoke(cli, ["compare", str(selected), str(current), *GATE_OPTIONS, "--non-interactive"])
    return result.exit_code


@pytest.fixture
def two_model_baselines(tmp_path: Path) -> Path:
    results = [_night("Fast CPU", 1.0, day) for day in range(2, 7)] + [
        _night("Slow CPU", 1.25, day) for day in range(2, 7)
    ]
    assert _build(tmp_path, results) == 0
    return tmp_path


def test_a_regression_on_one_model_fails_that_model_only(two_model_baselines: Path) -> None:
    assert _gate(two_model_baselines, _night("Slow CPU", 1.25 * 1.2)) == ExitCode.REGRESSION
    assert _gate(two_model_baselines, _night("Fast CPU", 1.0)) == ExitCode.SUCCESS
    assert _gate(two_model_baselines, _night("Slow CPU", 1.25)) == ExitCode.SUCCESS


def test_a_regression_on_the_fast_model_fails_against_the_fast_baseline(two_model_baselines: Path) -> None:
    assert _gate(two_model_baselines, _night("Fast CPU", 1.2)) == ExitCode.REGRESSION


def test_a_faster_model_cannot_fail_against_a_slower_baseline(two_model_baselines: Path) -> None:
    current = _night("Fast CPU", 1.0)
    slow_baseline = two_model_baselines / "out" / "slow-cpu.json"
    path = two_model_baselines / "current.json"
    path.write_text(json.dumps(current), encoding="utf-8")

    result = CliRunner().invoke(cli, ["compare", str(slow_baseline), str(path), *GATE_OPTIONS, "--non-interactive"])

    assert result.exit_code == ExitCode.SUCCESS, result.output


def test_a_model_without_a_baseline_is_not_compared(two_model_baselines: Path) -> None:
    assert _gate(two_model_baselines, _night("Unseen CPU", 3.0)) is None
