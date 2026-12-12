from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

from tests.uat.config import load_config
from tests.uat.orchestrator import shard_config
from tests.uat.phases.enumerate import Cell, enumerate_cells
from tests.uat.phases.execute import _reorder_for_topology


def _result_time(value: str) -> float:
    timestamp = datetime.fromisoformat(value)
    return (timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)).timestamp()


def release_shard(engine: str) -> tuple[Path, tuple[str, ...]]:
    jobs = yaml.safe_load(Path(".github/workflows/release-v2.yml").read_text(encoding="utf-8"))["jobs"]
    (match,) = (
        (job, platforms)
        for name, job in jobs.items()
        if name.startswith("uat-stage")
        for row in job["strategy"]["matrix"]["include"]
        if engine in (platforms := tuple(row["platforms"].split(",")))
    )
    job, platforms = match
    (config,) = (step["env"]["UAT_CONFIG"] for step in job["steps"] if "UAT_CONFIG" in step.get("env", {}))
    return Path(config), platforms


def _shared_plan(engine: str) -> list[Cell]:
    path, platforms = release_shard(engine)
    config = shard_config(load_config(path), platforms)
    pairs: dict[tuple[str, str], list[Cell]] = {}
    for cell in enumerate_cells(config):
        pairs.setdefault((cell.platform, cell.benchmark), []).append(cell)
    return [cell for group in _reorder_for_topology(pairs).values() for cell in sorted(group, key=lambda c: c.scale)]


def verify(root: Path, engine: str) -> tuple[str, str, str, str, str]:
    if root.name not in {"fresh", "shared"}:
        raise ValueError("expected evidence in a fresh or shared directory")
    logs = root / "logs"
    events = [line.split() for line in (logs / "events.txt").read_text(encoding="utf-8").splitlines()]
    actions = [row[2] for row in events]
    stopped = (
        actions[:2] == ["start", "kill"]
        and actions[-3:] in (["die", "stop", "destroy"], ["stop", "die", "destroy"])
        and all(action == "kill" for action in actions[2:-3])
    )
    if not stopped or len({row[1] for row in events}) != 1:
        raise ValueError("expected one uninterrupted container lifetime ending in Docker stop and teardown")
    timestamps = [int(row[0]) / 1e9 for row in events]
    if timestamps != sorted(timestamps):
        raise ValueError("invalid container event times")
    start, die = timestamps[0], timestamps[actions.index("die")]

    (ledger,) = logs.glob("uat_*/cells.jsonl")
    ledger_bytes = ledger.read_bytes()
    cells = [json.loads(line) for line in ledger_bytes.splitlines()]
    (joinorder,) = (c for c in cells if (c["platform"], c["benchmark"], c["scale"]) == (engine, "joinorder", 1))
    if joinorder["status"] != "passed" or joinorder["attempt"] != 1 or (root.name == "fresh" and len(cells) != 1):
        raise ValueError("expected a first-attempt JoinOrder pass, alone in the fresh arm")
    finalized = json.loads(ledger.with_suffix(".jsonl.finalized").read_text(encoding="utf-8"))
    summary = json.loads(ledger.with_name("uat_gate_summary.json").read_text(encoding="utf-8"))
    if hashlib.sha256(ledger_bytes).hexdigest() != summary["artifact_digests"]["cells_jsonl"]:
        raise ValueError("ledger digest does not match the sweep summary")
    if finalized["row_count"] != len(cells) or summary["verdict"] != "green" or summary["aborted"]:
        raise ValueError("expected a finalized green sweep")
    if root.name == "shared":
        actual = [Cell(c["platform"], c["benchmark"], c["scale"]) for c in cells if c["status"] == "passed"]
        if len(actual) != len(cells) or actual != _shared_plan(engine):
            raise ValueError("shared ledger must pass every planned shard cell in release order")
        if not any(c["platform"] == engine for c in cells[: cells.index(joinorder)]):
            raise ValueError("no preceding cell on the shared server")
    result_path = root / "results" / Path(joinorder["result_path"]).name
    result_bytes = result_path.read_bytes()
    if hashlib.sha256(result_bytes).hexdigest() != (logs / "joinorder.sha256").read_text(encoding="utf-8").strip():
        raise ValueError("JoinOrder result digest mismatch")
    result = json.loads(result_bytes)
    if (
        result["benchmark"]["id"] != joinorder["benchmark"]
        or result["benchmark"]["scale_factor"] != joinorder["scale"]
        or result["platform"]["name"] != {"doris": "Apache Doris", "lakesail": "LakeSail"}[engine]
        or not result_path.stem.endswith(f"_{result['run']['id']}")
    ):
        raise ValueError("JoinOrder result identity does not match the ledger")
    begin = _result_time(result["execution"]["timestamp"])
    end = _result_time(result["run"]["timestamp"])

    if end >= timestamps[1]:
        raise ValueError("JoinOrder overlapped container teardown")

    observed_image = _sampled_image(logs, events[0][1][:12], start, die, begin, end)
    with (logs / "runner.txt").open(encoding="utf-8") as runner:
        checkout, run_id, attempt, boot_id = runner.readline().split()
    if any(c["source_commit_sha"] != checkout for c in cells):
        raise ValueError("ledger checkout does not match the runner")
    identity = checkout, run_id, attempt, boot_id, observed_image
    if root.name == "shared" and identity != verify(root.with_name("fresh"), engine):
        raise ValueError("fresh and shared must use the same checkout, workflow attempt, VM and image")
    return identity


def _sampled_image(logs: Path, container_id: str, start: float, die: float, begin: float, end: float) -> str:
    previous = start
    first = None
    observed_image = None
    with (logs / "memory.txt").open(encoding="utf-8") as stream:
        next(stream)
        for line in stream:
            epoch, container, image, pid, host, limit, current, peak, kills = line.split()
            if not (
                container == container_id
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
    if sys.argv[1] == "--shard":
        path, platforms = release_shard(sys.argv[2])
        print(path, ",".join(platforms))
        sys.exit(0)
    verify(Path(sys.argv[1]), sys.argv[2])
