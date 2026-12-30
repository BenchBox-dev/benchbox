import json
import subprocess
import sys
from pathlib import Path

from pysail.spark import SparkConnectServer

root = Path(__file__).resolve().parents[2]
server = SparkConnectServer("127.0.0.1", 50051)
server.start(background=True)
try:
    subprocess.run(
        [sys.executable, str(Path(__file__).with_name("surface_results.py")), str(root), "lakesail", "result.json"]
        + sys.argv[1:],
        check=True,
    )
finally:
    server.stop()
for gate, rows in json.loads(Path("result.json").read_text(encoding="utf-8")).items():
    states = {query: state for query, state in rows.items() if not query.endswith("seconds")}
    print("RESULT", gate, "matched", sum(state == "match" for state in states.values()), "of", len(states))
    for query, state in states.items():
        if state != "match":
            print("RESULT", gate, query, state)
