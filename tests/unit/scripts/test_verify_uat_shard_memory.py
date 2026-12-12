from __future__ import annotations

import hashlib
import json

import pytest

from scripts.verify_uat_shard_memory import _shared_plan, verify

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write_summary(run):
    digest = hashlib.sha256((run / "cells.jsonl").read_bytes()).hexdigest()
    (run / "uat_gate_summary.json").write_text(
        json.dumps({"verdict": "green", "aborted": False, "artifact_digests": {"cells_jsonl": digest}})
    )


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "fresh"
    run = root / "logs/uat_test"
    run.mkdir(parents=True)
    (root / "results").mkdir()
    (root / "results/cell.json").write_text(
        json.dumps({"execution": {"timestamp": "1970-01-01T00:00:03"}, "run": {"timestamp": "1970-01-01T00:00:19"}})
    )
    (run / "cells.jsonl").write_text(
        json.dumps(
            {
                "platform": "doris",
                "benchmark": "joinorder",
                "scale": 1,
                "attempt": 1,
                "status": "passed",
                "result_path": "cell.json",
            }
        )
    )
    (run / "cells.jsonl.finalized").write_text('{"row_count":1}')
    _write_summary(run)
    return root


@pytest.mark.parametrize(
    ("actions", "seconds", "error"),
    [
        (["start", "die", "stop", "destroy"], [2, 10, 19.1, 21], None),
        (["start", "stop", "die", "destroy"], [2, 10, 19.1, 21], None),
        (["start", "die", "start", "die", "destroy"], [2, 10, 19, 21], "uninterrupted"),
        (["start", "die", "destroy"], [2, 10, 19, 21], "teardown"),
        (["start", "die", "stop", "destroy"], [2], "do not cover"),
        (["start", "die", "stop", "destroy"], [3.9, 10, 19, 21], "do not cover"),
        (["start", "die", "stop", "destroy"], [2, 19, 21], "incomplete cgroup coverage"),
    ],
)
def test_measurement_requires_a_sampled_uninterrupted_server(evidence, actions, seconds, error):
    actor = "a" * 64
    logs = evidence / "logs"
    (logs / "events.txt").write_text(
        "".join(f"{i * 1_000_000_000} {actor} {a}\n" for i, a in zip([1, 22, 23, 24, 25], actions, strict=False))
    )
    (logs / "memory.txt").write_text(
        "epoch container image pid host_available_kib limit_bytes current_bytes peak_bytes oom_kill\n"
        + "".join(f"{t} {actor[:12]} sha256:image 123 9000000 6442450944 1024 2048 0\n" for t in seconds)
    )
    if error:
        with pytest.raises(ValueError, match=error):
            verify(evidence, "doris")
    else:
        assert verify(evidence, "doris") == "sha256:image"


@pytest.mark.parametrize("change", ["none", "missing", "failed", "reordered", "wrong-digest", "early-stop"])
def test_shared_ledger_must_match_the_complete_release_plan(evidence, change):
    shared = evidence.with_name("shared")
    evidence.rename(shared)
    logs = shared / "logs"
    stop = 15 if change == "early-stop" else 21
    (logs / "events.txt").write_text(
        f"1000000000 actor start\n{stop}000000000 actor stop\n22000000000 actor die\n23000000000 actor destroy\n"
    )
    (logs / "memory.txt").write_text(
        "epoch container image pid host_available_kib limit_bytes current_bytes peak_bytes oom_kill\n"
        + "".join(f"{t} actor sha256:image 123 9000000 6442450944 1024 2048 0\n" for t in (2, 10, 19, 21))
    )
    ledger = logs / "uat_test/cells.jsonl"
    template = json.loads(ledger.read_bytes())
    cells = [
        template | {"platform": cell.platform, "benchmark": cell.benchmark, "scale": cell.scale}
        for cell in _shared_plan("doris")
    ]
    if change == "missing":
        cells.pop()
    elif change == "failed":
        cells[-1]["status"] = "failed"
    elif change == "reordered":
        cells[-2], cells[-1] = cells[-1], cells[-2]
    ledger.write_text("\n".join(json.dumps(row) for row in cells))
    ledger.with_suffix(".jsonl.finalized").write_text(json.dumps({"row_count": len(cells)}))
    _write_summary(ledger.parent)
    if change == "wrong-digest":
        with ledger.open("ab") as stream:
            stream.write(b"\n")
    if change == "none":
        assert verify(shared, "doris") == "sha256:image"
    else:
        errors = {"wrong-digest": "ledger digest", "early-stop": "overlapped container teardown"}
        with pytest.raises(ValueError, match=errors.get(change, "every planned shard cell")):
            verify(shared, "doris")


def test_retry_is_not_a_fresh_measurement(evidence):
    ledger = evidence / "logs/uat_test/cells.jsonl"
    ledger.write_text(json.dumps(json.loads(ledger.read_text(encoding="utf-8")) | {"attempt": 2}), encoding="utf-8")
    (evidence / "logs/events.txt").write_text(
        "1 container start\n2 container die\n3 container stop\n4 container destroy\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="first-attempt"):
        verify(evidence, "doris")
