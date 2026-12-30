import json
import sys
from pathlib import Path

for benchmark, rows in json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")).items():
    states = {query: state for query, state in rows.items() if not query.endswith(" seconds")}
    print(f"SUMMARY {benchmark}: {sum(state == 'match' for state in states.values())} of {len(states)} match")
    for query, state in states.items():
        if state != "match":
            print(f"MISMATCH {benchmark} {query}: {state}")
