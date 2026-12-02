from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.tpcdi.sources import digen
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER
from benchbox.utils.run_deadline import RunTimeoutError, own_run_deadline

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPORT = """TPC-DI Data Generation Report
=============================

Start Time: 2026-11-22T11:49:59-0500
End Time: 2026-11-22T11:50:06-0500
DIGen Version: 1.1.0
Scale Factor: {sf}
AuditTotalRecordsSummaryWriter - TotalRecords for Batch1: 1000
AuditTotalRecordsSummaryWriter - TotalRecords for Batch2: 20
AuditTotalRecordsSummaryWriter - TotalRecords for Batch3: 30
AuditTotalRecordsSummaryWriter - TotalRecords all Batches: 1050 {rate} records/second

Command options used: -sf {sf} -o {out}{space}
PDGF Version: PDGF v2.5_#1343_b4177
Java version: Azul Systems, Inc. 1.8.0_514
"""


def patch_child(monkeypatch: pytest.MonkeyPatch, fake: Any) -> None:
    real = digen.run_child

    def dispatch(command: list[str], **kwargs: Any) -> Any:
        if "-version" in command:
            return real(command, **kwargs)
        return fake(command, **kwargs)

    monkeypatch.setattr(digen, "run_child", dispatch)


def write_java_stub(home: Path, posix_body: str, windows_body: str) -> Path:
    on_windows = os.name == "nt"
    executable = home / "bin" / ("java.bat" if on_windows else "java")
    executable.parent.mkdir(parents=True, exist_ok=True)
    if on_windows:
        executable.write_bytes(f"@echo off\n{windows_body}".replace("\n", "\r\n").encode())
    else:
        executable.write_text(f"#!/bin/sh\n{posix_body}")
        executable.chmod(executable.stat().st_mode | stat.S_IEXEC)
    found = shutil.which("java", path=str(executable.parent))
    assert found is not None
    return Path(found)


def write_fake_java(home: Path, version: str) -> Path:
    return write_java_stub(
        home, f"echo 'openjdk version \"{version}\"' >&2\n", f'echo openjdk version "{version}" 1>&2\n'
    )


@pytest.fixture
def java_home(tmp_path: Path) -> Path:
    home = tmp_path / "jdk8"
    write_fake_java(home, "1.8.0_514")
    return home


@pytest.fixture
def environment(tmp_path: Path, java_home: Path) -> dict[str, str]:
    return {"JAVA_HOME": str(java_home), "PATH": str(tmp_path / "empty-path")}


@pytest.fixture
def tools_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    unpacked = tmp_path / "cache" / "tpcdi-tools" / "unpack" / "Tools"
    (unpacked / "PDGF").mkdir(parents=True)
    (unpacked / "DIGen.jar").write_bytes(b"jar")
    (unpacked / "PDGF" / "Constants.properties").write_text("OUTPUT_FILE_CALCMD5=0\n")
    monkeypatch.setattr(digen, "resolve_tools_dir", lambda: unpacked)
    return unpacked


def write_customer_management(path: Path, actions: int) -> None:
    body = "".join(
        f'<TPCDI:Action ActionType="NEW" ActionTS="2007-07-07T16:07:49"><Customer C_ID="{n}"/></TPCDI:Action>\n'
        for n in range(actions)
    )
    path.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<TPCDI:Actions xmlns:TPCDI="http://www.tpc.org/tpc-di">\n{body}</TPCDI:Actions>\n',
        encoding="utf-8",
    )


def fake_digen_output(command: list[str], *, scale: int | None = None) -> Path:
    out = Path(command[command.index("-o") + 1])
    sf = int(command[command.index("-sf") + 1]) if scale is None else scale
    for batch, rows in (("Batch1", 3), ("Batch2", 20), ("Batch3", 30)):
        (out / batch).mkdir(parents=True, exist_ok=True)
        (out / batch / "BatchDate.txt").write_text("2017-07-07\n")
        (out / batch / "DailyMarket.txt").write_text("row\n" * rows)
        (out / f"{batch}_audit.csv").write_text("a,b\n1,2\n")
    (out / "Batch1" / "FINWIRE1967Q1").write_text("finwire\n")
    (out / "Batch1" / "FINWIRE1967Q1_audit.csv").write_text("a,b\n")
    write_customer_management(out / "Batch1" / "CustomerMgmt.xml", 996)
    (out / "Generator_audit.csv").write_text("g\n")
    (out / digen.REPORT_NAME).write_text(REPORT.format(sf=sf, out=out, rate="1230775.87", space=" "))
    return out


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
            digen.generate(3, out, environ=environment)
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
            digen.generate(3, out, environ=environ)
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
