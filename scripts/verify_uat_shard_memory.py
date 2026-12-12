from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from tests.uat.config import load_config
from tests.uat.phases.enumerate import Cell, enumerate_cells
from tests.uat.phases.execute import _reorder_for_topology


def _result_time(value: str) -> float:
    timestamp = datetime.fromisoformat(value)
    return (timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)).timestamp()


def _shared_plan(engine: str) -> list[Cell]:
    if engine == "lakesail":
        stage, platforms = "02-docker-nonoltp", {"lakesail"}
    else:
        stage, platforms = "03-docker-oltp", {"doris", "singlestore"}
    config = load_config(Path("tests/uat/configs") / f"release-gate-{stage}.yaml")
    pairs: dict[tuple[str, str], list[Cell]] = {}
    for cell in enumerate_cells(config):
        if cell.platform in platforms:
            pairs.setdefault((cell.platform, cell.benchmark), []).append(cell)
    return [cell for group in _reorder_for_topology(pairs).values() for cell in sorted(group, key=lambda c: c.scale)]


def verify(root: Path, engine: str) -> str:
    logs = root / "logs"
    events = [line.split() for line in (logs / "events.txt").read_text(encoding="utf-8").splitlines()]
    actions = [row[2] for row in events]
    stopped = actions in (["start", "die", "stop", "destroy"], ["start", "stop", "die", "destroy"])
    if not stopped or len({row[1] for row in events}) != 1:
        raise ValueError("expected one uninterrupted container lifetime ending in Docker stop and teardown")
    timestamps = [int(row[0]) / 1e9 for row in events]
    if timestamps != sorted(timestamps):
        raise ValueError("invalid container event times")
    start, die = timestamps[0], timestamps[actions.index("die")]

    (ledger,) = logs.glob("uat_*/cells.jsonl")
    cells = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    (joinorder,) = (c for c in cells if (c["platform"], c["benchmark"], c["scale"]) == (engine, "joinorder", 1))
    if joinorder["status"] != "passed" or joinorder["attempt"] != 1 or (root.name == "fresh" and len(cells) != 1):
        raise ValueError("expected a first-attempt JoinOrder pass, alone in the fresh arm")
    finalized = json.loads(ledger.with_suffix(".jsonl.finalized").read_text(encoding="utf-8"))
    summary = json.loads(ledger.with_name("uat_gate_summary.json").read_text(encoding="utf-8"))
    if finalized["row_count"] != len(cells) or summary["verdict"] != "green" or summary["aborted"]:
        raise ValueError("expected a finalized green sweep")
    if root.name == "shared":
        actual = [Cell(c["platform"], c["benchmark"], c["scale"]) for c in cells if c["status"] == "passed"]
        if len(actual) != len(cells) or actual != _shared_plan(engine):
            raise ValueError("shared ledger must pass every planned shard cell in release order")
        if not any(c["platform"] == engine for c in cells[: cells.index(joinorder)]):
            raise ValueError("no preceding cell on the shared server")
    result_path = root / "results" / Path(joinorder["result_path"]).name
    result = json.loads(result_path.read_text(encoding="utf-8"))
    begin = _result_time(result["execution"]["timestamp"])
    end = _result_time(result["run"]["timestamp"])

    previous = start
    first = None
    observed_image = None
    with (logs / "memory.txt").open(encoding="utf-8") as stream:
        next(stream)
        for line in stream:
            epoch, container, image, pid, host, limit, current, peak, kills = line.split()
            if not (
                container == events[0][1][:12]
                and int(pid) > 0
                and int(host) > 0
                and int(limit) == 6 * 1024**3
                and 0 < int(current) <= int(peak)
                and int(kills) == 0
            ):
                raise ValueError("invalid container, cgroup limit, memory or OOM sample")
            sampled = float(epoch)
            if first is None:
                first, observed_image = sampled, image
            if image != observed_image or not 0 <= sampled - previous <= 10:
                raise ValueError("incomplete cgroup coverage or image change during the server lifetime")
            previous = sampled
    if first is None or observed_image is None or not first <= begin < end <= previous or not 0 <= die - previous <= 10:
        raise ValueError("samples do not cover JoinOrder on the observed server")
    return observed_image


if __name__ == "__main__":
    root = Path(sys.argv[1])
    image = verify(root, sys.argv[2])
    if root.name == "shared" and image != verify(root.with_name("fresh"), sys.argv[2]):
        sys.exit("fresh and shared servers used different images")
