from __future__ import annotations

import csv
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from benchbox.core.constants import (
    GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
    GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
)
from benchbox.core.data_fetch import load_manifest
from benchbox.core.joinorder.benchmark import JoinOrderBenchmark
from benchbox.core.joinorder.queries import CANONICAL_JOINORDER_QUERIES
from tests.uat.config import load_config
from tests.uat.orchestrator import shard_config
from tests.uat.phases.enumerate import Cell, enumerate_cells
from tests.uat.phases.execute import _reorder_for_topology
from tests.uat.phases.validate import _validate_publishable_form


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


@dataclass(frozen=True)
class Arm:
    identity: tuple[str, str, str, str, str]
    container: str
    result_id: str
    start: int
    destroy: int
    refused: bool


def _lifetime(logs: Path) -> tuple[str, list[int], int]:
    events = [line.split() for line in (logs / "events.txt").read_text(encoding="utf-8").splitlines()]
    actions = [row[2] for row in events]
    stopped = (
        actions[:2] == ["start", "kill"]
        and actions[-3:] in (["die", "stop", "destroy"], ["stop", "die", "destroy"])
        and all(action == "kill" for action in actions[2:-3])
    )
    if not stopped or len({row[1] for row in events}) != 1:
        raise ValueError("expected one uninterrupted container lifetime ending in Docker stop and teardown")
    timestamps = [int(row[0]) for row in events]
    if timestamps != sorted(timestamps):
        raise ValueError("invalid container event times")
    return events[0][1], timestamps, timestamps[actions.index("die")]


def _check_phases(ledger: Path, summary: dict, cells: list[dict], joinorder: dict) -> None:
    red = summary["verdict"] == "red"
    phases = {
        "preflight": 0,
        "execute": int(red),
        "validate": int(red and summary["validator_floor_breached"]),
        "package": 0,
        "report": int(red),
    }
    if summary["phase_exit_codes"] != phases or summary["cross_scale_floor_breached"]:
        raise ValueError("inconclusive: independent sweep phase failure")
    accounting = summary["accounting"]
    if any(
        accounting[key] for key in ("startup_failed", "died_mid_platform", "timed_out", "unreachable", "unvalidated")
    ):
        raise ValueError("inconclusive: incomplete sweep accounting")
    remaining = {Path(c["result_path"]).resolve() for c in cells}
    target = Path(joinorder["result_path"]).resolve()
    if len(remaining) != len(cells):
        raise ValueError("inconclusive: repeated result path")
    with ledger.with_name("validator_rollup.tsv").open(encoding="utf-8", newline="") as stream:
        rows = csv.DictReader((line for line in stream if not line.startswith("#")), delimiter="\t")
        for row in rows:
            path = Path(row["result_path"]).resolve()
            status = row["validator_status"]
            allowed = {"clean", "advisory_only"}
            if path != target:
                allowed.add("refused-by-cli")
            elif red:
                allowed = {"error"}
            if path not in remaining or status not in allowed:
                raise ValueError("inconclusive: unexpected or duplicate validation errors or outcomes")
            remaining.remove(path)
    if remaining:
        raise ValueError("inconclusive: missing validator outcomes")


def _ledger(root: Path, engine: str) -> tuple[list[dict], dict]:
    (ledger,) = (root / "logs").glob("uat_*/cells.jsonl")
    ledger_bytes = ledger.read_bytes()
    cells = [json.loads(line) for line in ledger_bytes.splitlines()]
    (joinorder,) = (c for c in cells if (c["platform"], c["benchmark"], c["scale"]) == (engine, "joinorder", 1))
    if joinorder["attempt"] != 1 or (root.name == "fresh" and len(cells) != 1):
        raise ValueError("expected first-attempt JoinOrder, alone in the fresh arm")
    finalized = json.loads(ledger.with_suffix(".jsonl.finalized").read_text(encoding="utf-8"))
    summary = json.loads(ledger.with_name("uat_gate_summary.json").read_text(encoding="utf-8"))
    if hashlib.sha256(ledger_bytes).hexdigest() != summary["artifact_digests"]["cells_jsonl"]:
        raise ValueError("ledger digest does not match the sweep summary")
    verdict = "green" if joinorder["status"] == "passed" else "red"
    if finalized["row_count"] != len(cells) or summary["verdict"] != verdict or summary["aborted"]:
        raise ValueError("expected a finalized, unaborted sweep with a matching verdict")
    if root.name == "shared":
        actual = [Cell(c["platform"], c["benchmark"], c["scale"]) for c in cells]
        if actual != _shared_plan(engine) or any(c["status"] != "passed" for c in cells if c is not joinorder):
            raise ValueError("expected every planned shard cell in release order, with no other failures")
        if not any(c["platform"] == engine for c in cells[: cells.index(joinorder)]):
            raise ValueError("no preceding cell on the shared server")
    _check_phases(ledger, summary, cells, joinorder)
    return cells, joinorder


def _query_failures(result: dict) -> Counter[str]:
    warmups = GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS
    iterations = GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS
    remaining = {
        (query_id, index, "warmup" if index < warmups else "measurement")
        for query_id in CANONICAL_JOINORDER_QUERIES
        for index in range(warmups + iterations)
    }
    failed_ids: Counter[str] = Counter()
    measured_failures = 0
    for query in result["queries"]:
        key = query["id"], query["iter"], query["run_type"]
        if key not in remaining or query["status"] not in {"SUCCESS", "FAILED"}:
            raise ValueError("incomplete or unexpected JoinOrder query workload")
        remaining.remove(key)
        if query.get("row_count_validation", {}).get("status") in {"FAILED", "ERROR"}:
            raise ValueError("inconclusive: independent JoinOrder row-count failure")
        if query["status"] == "FAILED":
            failed_ids[query["id"]] += 1
            measured_failures += query["run_type"] == "measurement"
    total = len(CANONICAL_JOINORDER_QUERIES) * iterations
    counts = result["summary"]["queries"]
    if remaining or (counts["total"], counts["passed"], counts["failed"]) != (
        total,
        total - measured_failures,
        measured_failures,
    ):
        raise ValueError("incomplete or inconsistent JoinOrder query counts")
    return failed_ids


def _allocator_error(message: str) -> bool:
    return "[MEM_LIMIT_EXCEEDED]" in message and "Cannot alloc:" in message


def _check_load(result: dict) -> None:
    manifest = load_manifest(JoinOrderBenchmark.data_manifest_path)
    benchmark = result["benchmark"]
    rows = {table.name: table.row_count for table in manifest.tables}
    loading = result["phases"]["data_loading"]
    if (
        any(
            benchmark.get(key) != getattr(manifest, key)
            for key in ("dataset_version", "manifest_hash", "data_archive_hash")
        )
        or {name: table["rows"] for name, table in result["tables"].items()} != rows
        or result["summary"]["data"]["rows_loaded"] != sum(rows.values())
        or loading["status"] != "SUCCESS"
        or loading["database_reused"]
    ):
        raise ValueError("inconclusive: JoinOrder load does not match its pinned dataset")


def _refused(joinorder: dict, result: dict, path: Path) -> bool:
    failures = joinorder["failed_queries"]
    failed_ids = _query_failures(result)
    errors = result.get("errors", [])
    if joinorder["status"] == "passed" and not failures and not failed_ids and not errors:
        return False
    if (
        joinorder["platform"] == "doris"
        and joinorder["status"] == "failed"
        and joinorder["failure_signature"] == "query_failure"
        and not joinorder["timed_out"]
        and joinorder["exit_code"] == 1
        and result["summary"]["queries"]["failed"] > 0
        and failures
        and {q["query_id"] for q in failures} <= failed_ids.keys()
        and all(_allocator_error(q["error"]) for q in failures)
        and all(e["phase"] == "query" and _allocator_error(e["message"]) for e in errors)
        and Counter(e["query_id"] for e in errors) == failed_ids
    ):
        (validation,) = _validate_publishable_form(path)
        expected = {
            "result admission is refused: failed_validation",
            "summary.validation must be 'passed' for public submissions (or 'no_reference' when no row-count reference exists), got 'partial'",
        }
        if set(validation.errors) != expected or validation.warnings:
            raise ValueError("inconclusive: independent JoinOrder validator finding")
        return True
    raise ValueError("inconclusive: JoinOrder neither passed nor demonstrated a Doris allocation refusal")


def verify(root: Path, engine: str) -> Arm:
    if root.name not in {"fresh", "shared"}:
        raise ValueError("expected evidence in a fresh or shared directory")
    logs = root / "logs"
    container, timestamps, die = _lifetime(logs)
    cells, joinorder = _ledger(root, engine)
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
    _check_load(result)
    begin = _result_time(result["execution"]["timestamp"])
    end = _result_time(result["run"]["timestamp"])

    if end >= timestamps[1] / 1e9:
        raise ValueError("JoinOrder overlapped container teardown")

    observed_image = _sampled_image(logs, container[:12], timestamps[0] / 1e9, die / 1e9, begin, end)
    with (logs / "runner.txt").open(encoding="utf-8") as runner:
        checkout, run_id, attempt, boot_id = runner.readline().split()
    if any(c["source_commit_sha"] != checkout for c in cells):
        raise ValueError("ledger checkout does not match the runner")
    identity = checkout, run_id, attempt, boot_id, observed_image
    arm = Arm(
        identity,
        container,
        result["run"]["id"],
        timestamps[0],
        timestamps[-1],
        _refused(joinorder, result, result_path),
    )
    if root.name == "shared":
        fresh = verify(root.with_name("fresh"), engine)
        if fresh.refused:
            raise ValueError("shared comparison requires a passing fresh control")
        if arm.identity != fresh.identity:
            raise ValueError("fresh and shared must use the same checkout, workflow attempt, VM and image")
        if fresh.container == arm.container or fresh.result_id == arm.result_id or fresh.destroy >= arm.start:
            raise ValueError("expected distinct runs on separate, sequential servers")
    return arm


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
    if verify(Path(sys.argv[1]), sys.argv[2]).refused:
        sys.exit("Verified Doris JoinOrder allocation refusal; benchmark failed")
