import os
import subprocess
import sys
from pathlib import Path

from benchbox.core.tpcdi.platform_profile import profile_for

ENGINE = os.environ["ENGINE"]

export = f"{os.environ['EVIDENCE']}/export001"
build = ["benchbox", "run", "--platform", "duckdb", "--benchmark", "tpcdi", "--scale", "0.01"]
build += ["--phases", "generate,load,power", "--non-interactive"]
subprocess.run(
    build, env=dict(os.environ, BENCHBOX_TPCDI_WAREHOUSE_EXPORT=export), stdin=subprocess.DEVNULL, check=True
)
baseline = [name.removesuffix("_on_equal_keys") for name in profile_for(ENGINE).appendix_modifications]
command = [sys.executable, "-u", "scripts/tpcdi/compare_warehouses.py", export, "--audit-only", "--broken-matrix"]
command += ["--audit-platform", ENGINE, "--execute-on", ENGINE]
command += ["--baseline-modifications", ",".join(baseline)]
command += ["--json", f"{os.environ['EVIDENCE']}/execute-{ENGINE}.json"]
done = subprocess.run(command, capture_output=True, text=True, check=False)
Path(os.environ["EVIDENCE"], f"execute-{ENGINE}.log").write_text(done.stdout + done.stderr, encoding="utf-8")
print(done.stdout, done.stderr, flush=True)
sys.exit(done.returncode)
