from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        sys.platform == "win32", reason="runs the Linux workflow step through bash with stub executables"
    ),
]

WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "measurement.yml"


@pytest.mark.parametrize("external_result", [False, True])
def test_uat_workflow_retains_invocation_results_under_replayable_paths(tmp_path: Path, external_result: bool) -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    step = next(
        step
        for step in workflow["jobs"]["measure"]["steps"]
        if step["name"] == "Run the ClickHouse UAT cells at the gate limits"
    )
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/bash\nshift 3\nexec "$PYTHON" "$@"\n', encoding="utf-8")
    fake_make = tmp_path / "make"
    fake_make.write_text(
        """#!/bin/bash
exec "$PYTHON" - "$@" <<'PY'
import json
import os
import sys
from pathlib import Path

args = dict(arg.split("=", 1) for arg in sys.argv[2:])
platform, benchmark = args["PLATFORM"], args["BENCHMARK"]
result_root = Path(os.environ["BENCHBOX_RESULTS_DIR"])
if os.environ["EXTERNAL_RESULT"] == "yes":
    result_root = Path(os.environ["WORK"])
result = result_root / "run.json"
result.write_text(benchmark)
print(json.dumps({
    "platform": platform,
    "benchmark": benchmark,
    "status": "passed",
    "result_path": str(result),
}))
PY
""",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    fake_make.chmod(0o755)
    out, work = tmp_path / "artifact", tmp_path / "work"
    work.mkdir()
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=WORKFLOW_PATH.parents[2],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PYTHON": sys.executable,
            "OUT": str(out),
            "WORK": str(work),
            "EXTERNAL_RESULT": "yes" if external_result else "no",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    replay = out.rename(tmp_path / "replay") / "uat"
    for stem, benchmark in (
        ("clickhouse-server-datavault", "datavault"),
        ("clickhouse-server-tpch", "tpch"),
        ("clickhouse-server-tpchavoc", "tpchavoc"),
        ("clickhouse-local-tpchavoc", "tpchavoc"),
        ("clickhouse-local-tpch", "tpch"),
    ):
        record = json.loads((replay / f"{stem}.out").read_text(encoding="utf-8"))
        if external_result:
            assert record["result_path"] is None
        else:
            result = replay / record["result_path"]
            assert result.is_relative_to(replay)
            assert result.read_text(encoding="utf-8") == benchmark
