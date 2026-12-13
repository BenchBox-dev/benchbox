from __future__ import annotations

import hashlib
import json
import shutil

import pytest
import yaml

from benchbox.core.data_fetch import load_manifest
from benchbox.core.joinorder.benchmark import JoinOrderBenchmark
from benchbox.core.joinorder.queries import CANONICAL_JOINORDER_QUERIES
from scripts.verify_uat_shard_memory import _shared_plan, release_shard, verify
from tests.uat.phases.enumerate import Cell

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write_summary(run, verdict="green", change=None):
    ledger = (run / "cells.jsonl").read_bytes()
    summary = {
        "verdict": verdict,
        "aborted": False,
        "artifact_digests": {"cells_jsonl": hashlib.sha256(ledger).hexdigest()},
    }
    red = int(verdict == "red")
    summary.update(
        phase_exit_codes={
            "preflight": 0,
            "execute": red,
            "validate": red,
            "package": int(change == "package"),
            "report": red,
        },
        validator_floor_breached=bool(red),
        cross_scale_floor_breached=False,
        accounting=dict.fromkeys(("startup_failed", "died_mid_platform", "timed_out", "unreachable"), 0)
        | {"unvalidated": int(change == "unvalidated-green")},
    )
    rows = ["result_path\tvalidator_status"]
    for cell in map(json.loads, ledger.splitlines()):
        status = "error" if cell["status"] == "failed" or change == "other-validator" else "clean"
        if change == "skipped-validator" and cell["benchmark"] == "joinorder":
            status = "refused-by-cli"
        if change == "duplicate-validator":
            rows.append(f"{cell['result_path']}\tclean")
        rows.append(f"{cell['result_path']}\t{status}")
    (run / "validator_rollup.tsv").write_text("\n".join(rows))
    (run / "uat_gate_summary.json").write_text(json.dumps(summary))


def _allocation_refusal(row, result, change="refusal"):
    error = "[MEM_LIMIT_EXCEEDED] Cannot alloc:512.00 MB"
    row.update(
        status="failed",
        failure_signature="query_failure",
        exit_code=1,
        timed_out=False,
        failed_queries=[{"query_id": "6f", "error": error}],
    )
    next(q for q in result["queries"] if q["id"] == "6f" and q["iter"] == 1)["status"] = "FAILED"
    result["summary"]["queries"].update(passed=338, failed=1)
    result["summary"]["validation"] = "partial"
    result["phases"]["validation"]["status"] = "PARTIAL"
    if change == "same-result-validator":
        result["queries"][0]["ms"] = -1
    if change == "wrong-answer":
        result["queries"][1]["row_count_validation"] = {"status": "FAILED", "expected": 1, "actual": 0}
    result["errors"] = [{"phase": "query", "query_id": "6f", "message": error}]
    if change == "unrelated-error":
        row["failed_queries"][0]["error"] = "unrelated"
    elif change in {"mixed-query-errors", "missing-query-error"}:
        next(q for q in result["queries"] if q["id"] == "6f" and q["iter"] == 2)["status"] = "FAILED"
        result["summary"]["queries"].update(passed=337, failed=2)
        if change == "mixed-query-errors":
            result["errors"].append({"phase": "query", "query_id": "6f", "message": "connection failed"})


def _alter_load(result, change):
    if change == "changed-manifest":
        result["benchmark"]["manifest_hash"] = "different"
    elif change == "missing-manifest":
        del result["benchmark"]["dataset_version"]
    elif change == "different-load":
        result["tables"]["aka_name"]["rows"] -= 1


def _write_result(root, path, result):
    path.write_text(json.dumps(result))
    (root / "logs/joinorder.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest())


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "fresh"
    run = root / "logs/uat_test"
    run.mkdir(parents=True)
    (root / "logs/runner.txt").write_text("checkout 123 1 boot\n")
    (root / "results").mkdir()
    result = root / "results/cell_1234.json"
    manifest = load_manifest(JoinOrderBenchmark.data_manifest_path)
    result.write_text(
        json.dumps(
            {
                "version": "2.2",
                "benchmark": {
                    "id": "joinorder",
                    "name": "JoinOrderBenchmark",
                    "scale_factor": 1.0,
                    **{
                        key: getattr(manifest, key) for key in ("dataset_version", "manifest_hash", "data_archive_hash")
                    },
                },
                "tables": {table.name: {"rows": table.row_count} for table in manifest.tables},
                "phases": {
                    "data_loading": {"status": "SUCCESS", "database_reused": False},
                    "power_test": {"status": "COMPLETED"},
                    "validation": {"status": "NO_REFERENCE"},
                },
                "platform": {"name": "Apache Doris", "version": "3.0"},
                "summary": {
                    "validation": "no_reference",
                    "data": {"rows_loaded": 74190187},
                    "queries": {"total": 339, "passed": 339, "failed": 0},
                },
                "queries": [
                    {
                        "id": key,
                        "iter": i,
                        "run_type": "measurement" if i else "warmup",
                        "status": "SUCCESS",
                        "ms": 10 + i,
                        "rows": 1,
                    }
                    for i in range(4)
                    for key in CANONICAL_JOINORDER_QUERIES
                ],
                "execution": {"timestamp": "1970-01-01T00:00:03"},
                "run": {"id": "1234", "timestamp": "1970-01-01T00:00:19", "total_duration_ms": 16000},
            }
        )
    )
    (root / "logs/joinorder.sha256").write_text(hashlib.sha256(result.read_bytes()).hexdigest())
    (run / "cells.jsonl").write_text(
        json.dumps(
            {
                "platform": "doris",
                "benchmark": "joinorder",
                "scale": 1,
                "attempt": 1,
                "status": "passed",
                "failed_queries": [],
                "result_path": result.name,
                "source_commit_sha": "checkout",
            }
        )
    )
    (run / "cells.jsonl.finalized").write_text('{"row_count":1}')
    _write_summary(run)
    return root


@pytest.mark.parametrize(
    ("actions", "seconds", "error"),
    [
        (["start", "kill", "die", "stop", "destroy"], [2, 10, 19.1, 21], None),
        (["start", "kill", "stop", "die", "destroy"], [2, 10, 19.1, 21], None),
        (["start", "kill", "kill", "stop", "die", "destroy"], [2, 10, 19.1, 21], None),
        (["start", "die", "stop", "destroy"], [2, 10, 19.1, 21], "uninterrupted"),
        (["start", "die", "start", "die", "destroy"], [2, 10, 19, 21], "uninterrupted"),
        (["start", "die", "destroy"], [2, 10, 19, 21], "teardown"),
        (["start", "kill", "die", "stop", "destroy"], [2], "do not cover"),
        (["start", "kill", "die", "stop", "destroy"], [3.9, 10, 19, 21], "do not cover"),
        (["start", "kill", "die", "stop", "destroy"], [2, 19, 21], "incomplete cgroup coverage"),
    ],
)
def test_measurement_requires_a_sampled_uninterrupted_server(evidence, actions, seconds, error):
    actor = "a" * 64
    logs = evidence / "logs"
    (logs / "events.txt").write_text(
        "".join(f"{i * 1_000_000_000} {actor} {a}\n" for i, a in zip([1, 20, 22, 23, 24, 25], actions, strict=False))
    )
    (logs / "memory.txt").write_text(
        "epoch container image pid host_available_kib limit_bytes current_bytes peak_bytes oom_kill\n"
        + "".join(f"{t} {actor[:12]} sha256:image 123 9000000 6442450944 1024 2048 0\n" for t in seconds)
    )
    if error:
        with pytest.raises(ValueError, match=error):
            verify(evidence, "doris")
    else:
        assert not verify(evidence, "doris").refused


@pytest.fixture
def release_matrix(tmp_path, monkeypatch):
    config_path, _ = release_shard("doris")
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config.update(benchmarks={"include": ["tpch", "joinorder"]}, scales={"rungs": [0.01]})
    fixture = tmp_path / "shard.yaml"
    fixture.write_text(yaml.safe_dump(config))
    workflow = tmp_path / ".github/workflows/release-v2.yml"
    workflow.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    def set_platforms(*platforms):
        job = {
            "strategy": {"matrix": {"include": [{"platforms": ",".join(platforms)}]}},
            "steps": [{"env": {"UAT_CONFIG": str(fixture)}}],
        }
        workflow.write_text(yaml.safe_dump({"jobs": {"uat-stage3": job}}))

    set_platforms("doris", "singlestore")
    return set_platforms


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "missing",
        "failed",
        "reordered",
        "digest",
        "early-stop",
        "checkout",
        "run",
        "attempt",
        "VM",
        "image",
        "same-container",
        "same-result",
        "overlap",
        "refusal",
        "unrelated-error",
        "incomplete-refusal",
        "package",
        "other-validator",
        "both-refused",
        "fresh-refused",
        "wrong-answer",
        "skipped-validator",
        "duplicate-validator",
        "changed-manifest",
        "missing-manifest",
        "different-load",
        "unvalidated-green",
        "same-result-validator",
        "mixed-query-errors",
        "missing-query-error",
        "truncated-pass",
        "truncated-refusal",
        "duplicate-query",
        "counts",
    ],
)
def test_shared_ledger_must_match_the_complete_release_plan(evidence, release_matrix, change):
    shared = evidence.with_name("shared")
    shutil.copytree(evidence, shared)
    logs = shared / "logs"
    shift = 0 if change == "overlap" else 30
    for directory, offset, actor in (
        (evidence, 0, "fresh"),
        (shared, shift, "fresh" if change == "same-container" else "shared"),
    ):
        trace = directory / "logs"
        signal = 15 if directory == shared and change == "early-stop" else 20
        events = [(1, "start"), (signal, "kill"), (21, "stop"), (22, "die"), (23, "destroy")]
        (trace / "events.txt").write_text("".join(f"{(offset + t) * 10**9} {actor} {action}\n" for t, action in events))
        (trace / "memory.txt").write_text(
            "epoch container image pid host_available_kib limit_bytes current_bytes peak_bytes oom_kill\n"
            + "".join(
                f"{offset + t} {actor} sha256:image 123 9000000 6442450944 1024 2048 0\n" for t in (2, 10, 19, 21)
            )
        )
    ledger = logs / "uat_test/cells.jsonl"
    template = json.loads(ledger.read_bytes())
    cells = [
        template
        | {
            "platform": cell.platform,
            "benchmark": cell.benchmark,
            "scale": cell.scale,
            "result_path": f"{cell.platform}-{cell.benchmark}.json",
        }
        for cell in [Cell("doris", "tpch", 0.01), Cell("doris", "joinorder", 1.0), Cell("singlestore", "tpch", 0.01)]
    ]
    run_id = "1234" if change == "same-result" else "5678"
    result_path = shared / "results" / f"cell_{run_id}.json"
    result = json.loads((evidence / "results/cell_1234.json").read_bytes())
    result["execution"]["timestamp"] = f"1970-01-01T00:00:{shift + 3:02}"
    result["run"].update(id=run_id, timestamp=f"1970-01-01T00:00:{shift + 19:02}")
    _alter_load(result, change)
    joinorder = cells[1]
    joinorder["result_path"] = result_path.name
    red = change in {
        "refusal",
        "unrelated-error",
        "incomplete-refusal",
        "truncated-refusal",
        "package",
        "other-validator",
        "same-result-validator",
        "mixed-query-errors",
        "wrong-answer",
        "missing-query-error",
        "both-refused",
    }
    if red:
        _allocation_refusal(joinorder, result, change)
    if change in {"fresh-refused", "both-refused"}:
        fresh_result_path = evidence / "results/cell_1234.json"
        fresh_result = json.loads(fresh_result_path.read_bytes())
        _allocation_refusal(template, fresh_result)
        _write_result(evidence, fresh_result_path, fresh_result)
        fresh_ledger = evidence / "logs/uat_test/cells.jsonl"
        fresh_ledger.write_text(json.dumps(template))
        _write_summary(fresh_ledger.parent, "red")
    if change in {"truncated-pass", "truncated-refusal"}:
        result["queries"].pop()
    elif change == "duplicate-query":
        result["queries"][-1] = result["queries"][0]
    elif change == "counts":
        result["summary"]["queries"]["passed"] -= 1
    _write_result(shared, result_path, result)
    if change in {"missing", "incomplete-refusal"}:
        cells.pop()
    elif change == "failed":
        cells[-1]["status"] = "failed"
    elif change == "reordered":
        cells[-2], cells[-1] = cells[-1], cells[-2]
    ledger.write_text("\n".join(json.dumps(row) for row in cells))
    ledger.with_suffix(".jsonl.finalized").write_text(json.dumps({"row_count": len(cells)}))
    _write_summary(ledger.parent, "red" if red else "green", change)
    if change == "digest":
        with ledger.open("ab") as stream:
            stream.write(b"\n")
    fields = {"checkout": 0, "run": 1, "attempt": 2, "VM": 3}
    if change in fields:
        runner = logs / "runner.txt"
        identity = runner.read_text(encoding="utf-8").split()
        identity[fields[change]] = "other"
        runner.write_text(" ".join(identity))
        if change == "checkout":
            ledger.write_text("\n".join(json.dumps(row | {"source_commit_sha": "other"}) for row in cells))
            _write_summary(ledger.parent)
    elif change == "image":
        memory = logs / "memory.txt"
        memory.write_bytes(memory.read_bytes().replace(b"sha256:image", b"sha256:other"))
    if change in {"none", "refusal"}:
        assert verify(shared, "doris").refused == red
    else:
        errors = {
            "digest": "ledger digest",
            "early-stop": "overlapped container teardown",
            "unrelated-error": "inconclusive",
            "package": "independent sweep phase",
            "unvalidated-green": "incomplete sweep accounting",
            "same-result-validator": "independent JoinOrder validator finding",
            "wrong-answer": "row-count failure",
            **dict.fromkeys(("duplicate-validator", "skipped-validator"), "validation errors"),
            **dict.fromkeys(("changed-manifest", "missing-manifest", "different-load"), "pinned dataset"),
            **dict.fromkeys(("mixed-query-errors", "missing-query-error"), "inconclusive"),
            "other-validator": "validation errors",
            **dict.fromkeys(("both-refused", "fresh-refused"), "passing fresh control"),
            **dict.fromkeys(("truncated-pass", "truncated-refusal", "counts", "duplicate-query"), "JoinOrder query"),
            **dict.fromkeys(("same-container", "same-result", "overlap"), "separate, sequential servers"),
            **dict.fromkeys((*fields, "image"), "same checkout, workflow attempt, VM and image"),
        }
        with pytest.raises(ValueError, match=errors.get(change, "every planned shard cell")):
            verify(shared, "doris")


def test_release_matrix_order_controls_the_replay(release_matrix):
    release_matrix("singlestore", "doris")
    assert _shared_plan("doris") == [
        Cell("singlestore", "tpch", 0.01),
        Cell("doris", "tpch", 0.01),
        Cell("doris", "joinorder", 1.0),
    ]


@pytest.mark.parametrize("field", ["digest", "benchmark", "scale", "platform", "id"])
def test_rejects_substituted_result(evidence, field):
    (evidence / "logs/events.txt").write_text(
        "1000000000 c start\n20000000000 c kill\n21000000000 c stop\n22000000000 c die\n23000000000 c destroy\n"
    )
    path = evidence / "results/cell_1234.json"
    result = json.loads(path.read_bytes())
    if field == "benchmark":
        result["benchmark"]["id"] = "tpch"
    elif field == "scale":
        result["benchmark"]["scale_factor"] = 0.1
    elif field == "platform":
        result["platform"]["name"] = "LakeSail"
    elif field == "id":
        result["run"]["id"] = "other"
    path.write_text(json.dumps(result) + "\n")
    if field != "digest":
        (evidence / "logs/joinorder.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="result digest" if field == "digest" else "result identity"):
        verify(evidence, "doris")


def test_unknown_arm_cannot_skip_completeness(evidence):
    renamed = evidence.rename(evidence.with_name("downloaded-artifact"))
    with pytest.raises(ValueError, match="fresh or shared"):
        verify(renamed, "doris")


def test_retry_is_not_a_fresh_measurement(evidence):
    ledger = evidence / "logs/uat_test/cells.jsonl"
    ledger.write_text(json.dumps(json.loads(ledger.read_text(encoding="utf-8")) | {"attempt": 2}), encoding="utf-8")
    (evidence / "logs/events.txt").write_text(
        "1 container start\n2 container kill\n3 container die\n4 container stop\n5 container destroy\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="first-attempt"):
        verify(evidence, "doris")
