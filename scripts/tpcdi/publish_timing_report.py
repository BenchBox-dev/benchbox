import collections
import glob
import json
import statistics
import sys

sides = collections.defaultdict(lambda: collections.defaultdict(list))
copies = collections.defaultdict(list)
for path in sorted(glob.glob(f"{sys.argv[1]}/*-*/results/**/*.json", recursive=True)):
    if ".plans" in path or ".tuning" in path or "manifest" in path:
        continue
    side = path[len(sys.argv[1]) + 1 :].split("-")[0]
    with open(path, encoding="utf-8") as result:
        for query in json.load(result).get("queries", []):
            sides[side][query.get("id") or query.get("query_id")].append(query.get("ms", 0) / 1000)
for path in sorted(glob.glob(f"{sys.argv[1]}/*.jsonl")):
    side = path.rsplit("/", 1)[1].split("-")[0]
    with open(path, encoding="utf-8") as log:
        entries = [json.loads(line) for line in log]
    published = [entry["publish"] for entry in entries if "publish" in entry]
    sides[side]["publish_total_per_run"].append(sum(published))
    sides[side]["publications_per_run"].append(len(published))
    total = 0.0
    for entry in entries:
        if "copy" in entry:
            copies[(side, entry["copy"])].append((entry["seconds"], entry["rows"]))
            total += entry["seconds"]
    sides[side]["copy_total_per_run"].append(total)
for side, series in sorted(sides.items()):
    for name, values in sorted(series.items()):
        print(side, name, "median", round(statistics.median(values), 2), [round(value, 2) for value in values])
for (side, table), values in sorted(copies.items()):
    seconds = [value[0] for value in values]
    print(
        side,
        "copy",
        table,
        "n",
        len(values),
        "median_s",
        round(statistics.median(seconds), 3),
        "rows",
        sorted({value[1] for value in values}),
    )
