import json
import platform as host
import sys
from collections import defaultdict
from pathlib import Path

from tests.uat.runner import run_cell


def cpu_model() -> str:
    for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return host.processor()


def query_times(node: object, found: dict[str, list[float]]) -> None:
    if isinstance(node, dict):
        name = node.get("id", node.get("query_id"))
        spent = node.get("ms", node.get("execution_time_ms"))
        if name is not None and isinstance(spent, (int, float)):
            found[str(name)].append(float(spent))
        for value in node.values():
            query_times(value, found)
    elif isinstance(node, list):
        for value in node:
            query_times(value, found)


def main(label: str, benchmark: str, scale: float, platform: str = "dask-df") -> int:
    result = run_cell(
        platform=platform,
        benchmark=benchmark,
        scale=scale,
        timeout_s=2400,
        memory_limit_gib=13,
        phases="load,power",
        log_dir=Path("proof-logs"),
        release_gate_runtime_envelopes=True,
    )
    print(
        f"REPEAT {label} {benchmark}@{scale:g} status={result.status} seconds={result.elapsed_s:.0f} cpu={cpu_model()}",
        flush=True,
    )
    print(f"DETAIL {result}", flush=True)
    if result.result_path:
        found: dict[str, list[float]] = defaultdict(list)
        query_times(json.loads(Path(result.result_path).read_text(encoding="utf-8")), found)
        slowest = sorted(found.items(), key=lambda item: -sum(item[1]) / len(item[1]))[:12]
        print("SLOWEST " + " ".join(f"{name}={sum(times) / len(times) / 1000:.1f}s" for name, times in slowest))
    return 0 if result.status == "passed" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], float(sys.argv[3]), *sys.argv[4:]))
