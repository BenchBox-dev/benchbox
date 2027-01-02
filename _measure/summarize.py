import json
import sys
from collections import defaultdict
from pathlib import Path

for run in sorted(path for path in Path(sys.argv[1]).iterdir() if (path / "commit.txt").is_file()):
    print(f"== {run.name} {(run / 'commit.txt').read_text().strip()[:10]}")
    timings = run / "export" / "step-timings.json"
    if not timings.is_file():
        print("no step timings")
        continue
    records = json.loads(timings.read_text())
    for keys in (("part",), ("phase",), ("phase", "part")):
        totals: dict[str, float] = defaultdict(float)
        for record in records:
            totals["/".join(record[key] for key in keys)] += record["seconds"]
        print(" ".join(f"{name}={seconds:.3f}" for name, seconds in sorted(totals.items())))
    for path in sorted((run / "results").rglob("*.json")):
        block = (json.loads(path.read_text()).get("benchmark") or {}).get("tpcdi")
        if block:
            audit = block["audit"]
            digest = block["etl"]["sql_sha256"][:12]
            print(f"audit {audit['tests_ok']}/{audit['tests_total']} digest {digest}")
            print("timing", json.dumps(block["timing"]))
