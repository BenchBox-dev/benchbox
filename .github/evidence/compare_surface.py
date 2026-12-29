import json
import sys
from pathlib import Path

before, after = (json.loads(Path(path).read_text(encoding="utf-8")) for path in sys.argv[1:3])
assert any(state == "match" for rows in before.values() for state in rows.values()), "the baseline matched nothing"
worse, better, both = [], [], []
for name in after:
    for query_id, state in after[name].items():
        if query_id.endswith(" seconds"):
            continue
        old = before.get(name, {}).get(query_id, "missing")
        if old == "match" and state != "match":
            worse.append((name, query_id, state))
        elif old != "match" and state == "match":
            better.append((name, query_id, old[:120]))
        elif state != "match":
            both.append((name, query_id, state[:120]))
for name in before:
    lost = [q for q, state in before[name].items() if state == "match" and q not in after.get(name, {})]
    worse.extend((name, q, "not run") for q in lost)
print("matched before", sum(s == "match" for rows in before.values() for s in rows.values()))
print("matched after", sum(s == "match" for rows in after.values() for s in rows.values()))
for title, rows in (("WORSE", worse), ("BETTER", better), ("DIFFERENT IN BOTH", both)):
    for row in rows:
        print(title, *row)
print("RESULT", "NOTHING WORSE" if not worse else f"{len(worse)} WORSE")
sys.exit(bool(worse))
