from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from benchbox.utils import heavy_sentinel as hs, linux_machine as lm

pytestmark = [pytest.mark.unit, pytest.mark.medium]
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process semantics")


def _await_published_pid(path: Path, *, deadline: float, pause: Callable[[], None] = lambda: time.sleep(0.05)) -> int:
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        if text.endswith("\n"):
            return int(text)
        pause()
    raise TimeoutError(f"{path} never received a complete pid line")


@posix_only
def test_the_real_stop_process_is_group_killed_with_its_output_kept_and_no_leaked_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "container"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'case "$1 $2" in\n'
        '  "machine list") echo \'[{"id":"m","status":"running"}]\'; exit 0 ;;\n'
        '  "machine run") exit 0 ;;\n'
        "esac\n"
        'echo "Error: apiserver not responding" >&2\n'
        f"sleep 300 & echo $! > {tmp_path}/worker.pid\n"
        "trap '' TERM\n"
        "wait\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(lm.GUEST_POWEROFF_WAIT_ENV, "0")
    monkeypatch.setattr(lm, "STOP_KILL_STEP_SECONDS", 0.3)
    handle = hs.start_machine_stop("m")
    worker = _await_published_pid(tmp_path / "worker.pid", deadline=time.monotonic() + 20)
    assert handle.poll() is None
    handle.kill()
    assert handle.poll() is not None
    assert "Error: apiserver not responding" in handle.output()
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(worker, 0)
