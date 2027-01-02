from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from benchbox.utils import cpu_use
from benchbox.utils.cpu_use import CpuReading, cpu_use_since, read_cpu

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BURN = "import time\nend = time.process_time() + 0.6\nwhile time.process_time() < end: pass"
BURN_AND_WAIT = (
    "import sys, time\nend = time.process_time() + 0.6\nwhile time.process_time() < end: pass\n"
    "print('done', flush=True)\nsys.stdin.read()"
)


def test_windows_cannot_account_for_terminated_workers(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cpu_use, "os", SimpleNamespace(name="nt"))
    assert read_cpu() is None
    assert cpu_use_since(CpuReading(1, 0, 0), engine_in_process_tree=True) is None


@pytest.mark.skipif(sys.platform == "win32", reason="No cumulative child CPU times")
def test_work_in_a_child_that_already_exited_counts_as_benchboxs_own():
    start = read_cpu()
    subprocess.run([sys.executable, "-c", BURN], check=True)
    use = cpu_use_since(start, engine_in_process_tree=True)

    assert use is not None
    assert use["benchbox_cpu_seconds"] >= 0.5


@pytest.mark.skipif(sys.platform == "win32", reason="No cumulative child CPU times")
def test_work_in_a_child_that_is_still_running_counts_as_benchboxs_own():
    start = read_cpu()
    with subprocess.Popen(
        [sys.executable, "-c", BURN_AND_WAIT], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as child:
        assert child.stdout is not None and child.stdin is not None
        child.stdout.readline()
        use = cpu_use_since(start, engine_in_process_tree=True)
        child.stdin.close()

    assert use is not None
    assert use["benchbox_cpu_seconds"] >= 0.5


def test_use_is_the_difference_between_two_readings_and_never_negative(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cpu_use, "read_cpu", lambda: CpuReading(110.0, 250.0, 30.0))

    use = cpu_use_since(CpuReading(100.0, 200.0, 35.0), engine_in_process_tree=False)

    assert use == {
        "duration_seconds": 10.0,
        "machine_cpu_seconds": 50.0,
        "benchbox_cpu_seconds": 0.0,
        "engine_in_process_tree": False,
    }


def test_an_unreadable_counter_gives_no_figure(monkeypatch: pytest.MonkeyPatch):
    def unreadable() -> float:
        raise OSError("no counters")

    monkeypatch.setattr(cpu_use, "_machine_seconds", unreadable)

    assert read_cpu() is None
    assert cpu_use_since(None, engine_in_process_tree=True) is None
