import json
import sys
from pathlib import Path

label, results = sys.argv[1:]
for path in Path(results).rglob("*.json"):
    for query in json.loads(path.read_text(encoding="utf-8")).get("queries", []):
        print(f"PHASE {label} {query['id']} {query['ms'] / 1000:.3f}s rows={query.get('rows')} {query['status']}")
