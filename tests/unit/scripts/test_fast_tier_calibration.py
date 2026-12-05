from __future__ import annotations

import json
import multiprocessing
import multiprocessing.dummy
import threading
import types
from pathlib import Path

import pytest

from scripts import fast_tier_calibration as calibration

pytestmark = [pytest.mark.unit, pytest.mark.fast]


PROCESS_CONTEXT = multiprocessing.get_context()
THREAD_CONTEXT = types.SimpleNamespace(Barrier=threading.Barrier, Pool=multiprocessing.dummy.Pool)


@pytest.fixture(autouse=True)
def thread_backed_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibration.multiprocessing, "get_context", lambda: THREAD_CONTEXT)


def test_workload_is_deterministic_and_depends_on_iterations() -> None:
    assert calibration.run_workload(1000) == calibration.run_workload(1000)
    assert calibration.run_workload(1000) != calibration.run_workload(1001)


def test_measure_workload_reports_every_repeat_and_the_best() -> None:
    result = calibration.measure_workload(iterations=1000, repeats=3)

    assert result["iterations"] == 1000
    assert result["checksum"] == calibration.run_workload(1000)
    assert len(result["run_seconds"]) == 3
    assert result["best_seconds"] == min(result["run_seconds"])


def test_record_aggregates_collection_lines_and_tolerates_a_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calibration, "CALIBRATION_ITERATIONS", 1000)
    collection = tmp_path / "collection.jsonl"
    collection.write_text(
        '{"process": "gw0", "seconds": 1.5}\n{"process": "gw1", "seconds": 2.5}\n',
        encoding="utf-8",
    )
    output = tmp_path / "out" / "calibration.json"

    assert (
        calibration.main(["--collection-file", str(collection), "--output", str(output), "--parallel-processes", "2"])
        == 0
    )
    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["schema"] == 1
    assert record["collection"] == {"processes": 2, "max_seconds": 2.5, "seconds": [1.5, 2.5]}
    assert record["workload"]["best_seconds"] >= 0

    missing = tmp_path / "missing.jsonl"
    assert calibration.build_record(missing)["collection"] == {"processes": 0, "max_seconds": None, "seconds": []}


def test_calibration_records_which_attempt_measured_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(calibration, "CALIBRATION_ITERATIONS", 1000)
    collection = tmp_path / "collection.jsonl"
    output = tmp_path / "calibration.json"
    assert (
        calibration.main(
            [
                "--collection-file",
                str(collection),
                "--output",
                str(output),
                "--run-id",
                "77",
                "--run-attempt",
                "3",
                "--parallel-processes",
                "2",
            ]
        )
        == 0
    )
    assert json.loads(output.read_text(encoding="utf-8"))["measured_in"] == {"run_id": "77", "run_attempt": "3"}


def test_cpu_model_is_read_from_cpuinfo_and_normalized_like_the_perf_smoke_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("processor\t: 0\nmodel name\t:  AMD  EPYC 7763   64-Core Processor\n", encoding="utf-8")
    monkeypatch.setattr(calibration.platform, "system", lambda: "Linux")

    assert calibration.read_cpu_model(cpuinfo) == "amd epyc 7763 64-core processor"


def test_cpu_model_falls_back_to_the_processor_name_or_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibration.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(calibration.platform, "processor", lambda: "ARM  M2")
    assert calibration.read_cpu_model(tmp_path / "absent") == "arm m2"

    monkeypatch.setattr(calibration.platform, "system", lambda: "Linux")
    monkeypatch.setattr(calibration.platform, "processor", lambda: "")
    assert calibration.read_cpu_model(tmp_path / "absent") is None


def test_the_record_carries_the_cpu_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibration, "CALIBRATION_ITERATIONS", 1000)
    monkeypatch.setattr(calibration, "read_cpu_model", lambda: "test cpu")

    assert calibration.build_record(tmp_path / "missing.jsonl")["cpu_model"] == "test cpu"


def test_parallel_probe_runs_one_process_per_requested_slot_and_records_best_and_median() -> None:
    result = calibration.measure_parallel_workload(processes=3, iterations=1000, repeats=2, context=THREAD_CONTEXT)

    assert result["processes"] == 3
    assert len(result["run_seconds"]) == 3
    assert all(len(runs) == 2 for runs in result["run_seconds"])
    bests = sorted(min(runs) for runs in result["run_seconds"])
    assert result["best_seconds"] == bests[0]
    assert result["median_seconds"] == bests[1]


def test_main_records_the_parallel_probe_in_the_calibration_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(calibration, "CALIBRATION_ITERATIONS", 1000)
    output = tmp_path / "calibration.json"

    assert (
        calibration.main(
            ["--collection-file", str(tmp_path / "none.jsonl"), "--output", str(output), "--parallel-processes", "2"]
        )
        == 0
    )

    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["parallel_probe"]["processes"] == 2
    assert record["parallel_probe"]["best_seconds"] <= record["parallel_probe"]["median_seconds"]
    assert "Parallel probe best" in capsys.readouterr().out


def test_a_failing_parallel_probe_keeps_the_single_probe_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calibration, "CALIBRATION_ITERATIONS", 1000)

    def broken(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise RuntimeError("no processes")

    monkeypatch.setattr(calibration, "measure_parallel_workload", broken)
    output = tmp_path / "calibration.json"

    assert calibration.main(["--collection-file", str(tmp_path / "none.jsonl"), "--output", str(output)]) == 0
    record = json.loads(output.read_text(encoding="utf-8"))
    assert "parallel_probe" not in record
    assert record["workload"]["best_seconds"] >= 0


def test_parallel_probe_runs_in_real_worker_processes() -> None:
    result = calibration.measure_parallel_workload(processes=2, iterations=1000, repeats=2, context=PROCESS_CONTEXT)

    assert result["processes"] == 2
    assert [len(runs) for runs in result["run_seconds"]] == [2, 2]
    assert result["best_seconds"] <= result["median_seconds"]
