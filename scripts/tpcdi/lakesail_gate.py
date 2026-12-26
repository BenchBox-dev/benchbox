from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).parent
PYTHON = sys.executable
BENCHBOX = str(Path(PYTHON).parent / "benchbox")


def step(label: str, command: list[str], environment: dict[str, str] | None = None) -> bool:
    status = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL).returncode
    print(label, "EXIT", status, flush=True)
    return status == 0


def report(out: Path, platform: str) -> bool:
    audited = False
    for path in glob.glob(f"{out}/results/*.json"):
        if path.endswith(".manifest.json"):
            continue
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        block = data["benchmark"]["tpcdi"]
        audit = block["audit"]
        print("AUDIT", platform, audit["tests_ok"], "of", audit["tests_total"], audit["excluded"], audit["failed"])
        audited = audit["tests_ok"] == 258 and audit["tests_total"] == 258 and data["summary"]["validation"] == "passed"
        print("VALIDATION", platform, data["summary"]["validation"])
        print("TIMING", platform, json.dumps(block["timing"]["monotonic_seconds"]), block.get("row_counts"))
    return audited


def main(scale: str) -> int:
    work = Path(os.environ["RUNNER_TEMP"]) / f"gate-{scale}"
    print("SAIL", subprocess.run(["sail", "--version"], capture_output=True, text=True).stdout.strip())
    passed = True
    exports = []
    for platform in ("duckdb", "lakesail-df"):
        out = work / f"out-{platform}"
        out.mkdir(parents=True, exist_ok=True)
        export = work / f"export-{platform}"
        exports.append(str(export))
        environment = dict(os.environ, BENCHBOX_OUTPUT_DIR=str(out), BENCHBOX_TPCDI_WAREHOUSE_EXPORT=str(export))
        extra = ["--platform-option", "allow_third_party_extensions=true"] if platform == "duckdb" else []
        run = [BENCHBOX, "run", "--platform", platform, "--benchmark", "tpcdi", "--scale", scale]
        run += ["--phases", "generate,load,power", *extra, "--non-interactive"]
        passed &= step(f"RUN {platform}", [PYTHON, str(SCRIPTS / "peak_memory.py"), *run], environment)
        if float(scale) < 1:
            passed &= step(f"RESULT CHECK {platform}", [PYTHON, str(SCRIPTS / "check_subscale_result.py"), str(out)])
        passed &= report(out, platform)
    passed &= step("COMPARE", [PYTHON, str(SCRIPTS / "compare_cross_engine.py"), *exports])
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
