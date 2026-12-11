from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.tpcdi.sources import digen
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER
from benchbox.utils.run_deadline import RunTimeoutError, own_run_deadline
from tests.unit.core.tpcdi.test_digen_source import (
    environment,
    fake_digen_output,
    java_home,
    patch_child,
    tools_dir,
    write_java_stub,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_a_deadline_that_expires_after_the_child_ends_the_run_and_keeps_the_marker(
    tmp_path: Path, tools_dir: Path, environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        fake_digen_output(command)
        time.sleep(1.2)
        return subprocess.CompletedProcess(command, 0, "", "")

    patch_child(monkeypatch, run)
    out = tmp_path / "out"
    with own_run_deadline(1):
        with pytest.raises(RunTimeoutError):
            digen.generate(3, out, environ=environment, backend="legacy")
    assert (out / GENERATION_IN_PROGRESS_MARKER).exists()
    assert not (out / MANIFEST_FILENAME).exists()


def test_java_probe_is_bound_by_the_run_deadline(tmp_path: Path) -> None:
    home = tmp_path / "hungjdk"
    write_java_stub(home, "exec sleep 60\n", "ping -n 8 127.0.0.1 >nul\n")
    started = time.monotonic()
    with own_run_deadline(1):
        with pytest.raises(RunTimeoutError):
            digen.find_supported_java({"JAVA_HOME": str(home), "PATH": ""})
    assert time.monotonic() - started < 30


@pytest.mark.skipif(
    os.name == "nt", reason="the stub records its shell pid and the test probes it with os.kill(pid, 0)"
)
def test_run_time_limit_ends_the_child_and_the_ended_generation_is_not_reused(tmp_path: Path, tools_dir: Path) -> None:
    pid_file = tmp_path / "child.pid"
    home = tmp_path / "slowjdk"
    write_java_stub(
        home,
        'if [ "$1" = "-version" ]; then echo \'openjdk version "1.8.0_1"\' >&2; exit 0; fi\n'
        f"echo $$ > {pid_file}\nexec sleep 60\n",
        "",
    )
    out = tmp_path / "out"
    environ = {"JAVA_HOME": str(home), "PATH": ""}

    started = time.monotonic()
    with own_run_deadline(1):
        with pytest.raises(RunTimeoutError) as excinfo:
            digen.generate(3, out, environ=environ, backend="legacy")
    assert time.monotonic() - started < 30
    assert "BenchBox stopped DIGen" in str(excinfo.value)

    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert (out / GENERATION_IN_PROGRESS_MARKER).exists()
    assert not (out / MANIFEST_FILENAME).exists()
    assert digen._reusable_staging(out.resolve(), 3) is None
