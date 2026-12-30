import json
import re
import sys
from pathlib import Path

from tests.uat.config import load_config
from tests.uat.runner import run_cell

CONFIG = "tests/uat/configs/release-gate-01-native-dataframe.yaml"


def money_labels(node: object) -> set[str]:
    if isinstance(node, dict):
        found = {str(value) for key, value in node.items() if key == "money_type"}
        return found.union(*(money_labels(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(money_labels(value) for value in node))
    return set()


def main(platform: str, benchmark: str, scale: float) -> int:
    execute = load_config(CONFIG).execute
    result = run_cell(
        platform=platform,
        benchmark=benchmark,
        scale=scale,
        timeout_s=execute.per_cell_timeout_s,
        memory_limit_gib=13,
        phases="load,power",
        log_dir=Path("proof-logs"),
        release_gate_runtime_envelopes=True,
    )
    log = Path(result.log_path).read_text(encoding="utf-8", errors="replace")
    peaks = re.findall(r"UAT_PEAK_RSS_GIB=([\d.]+)", log)
    labels: set[str] = set()
    if result.result_path:
        labels = money_labels(json.loads(Path(result.result_path).read_text(encoding="utf-8")))
    print(
        f"PROOF {platform} {benchmark}@{scale:g} status={result.status} seconds={result.elapsed_s:.0f} "
        f"peak_gib={peaks[-1] if peaks else 'unknown'} money={sorted(labels) or 'none'}",
        flush=True,
    )
    if result.status != "passed":
        print(log[-6000:], flush=True)
    return 0 if result.status == "passed" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], float(sys.argv[3])))
