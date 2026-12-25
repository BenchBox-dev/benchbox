from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from benchbox.utils.organized_publication import STAGING_PREFIX, staged_output

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

KILLED_RUN = """
import os, sys
from pathlib import Path
from benchbox.utils.organized_publication import staged_output

with staged_output(Path(sys.argv[1])) as staging:
    (staging / "part.parquet").write_bytes(b"PAR1")
    os._exit(0)
"""


def test_the_next_run_removes_staging_left_by_a_killed_run_but_not_by_a_live_one(tmp_path: Path) -> None:
    output = tmp_path / "data"
    subprocess.run([sys.executable, "-c", KILLED_RUN, str(output)], check=True, timeout=120)
    (abandoned,) = output.glob(f"{STAGING_PREFIX}*")

    with staged_output(output) as live, staged_output(output):
        assert not abandoned.exists()
        assert live.is_dir()
