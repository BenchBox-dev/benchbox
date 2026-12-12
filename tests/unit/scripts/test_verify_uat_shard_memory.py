from __future__ import annotations

import json

import pytest

from scripts.verify_uat_shard_memory import verify

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
    (run / "uat_gate_summary.json").write_text('{"verdict":"green","aborted":false}')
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


@pytest.mark.parametrize("tail", [[], [{"benchmark": "ssb", "status": "failed"}], [{"benchmark": "ssb"}]])
def test_shared_arm_rejects_missing_failed_or_out_of_order_cells(evidence, tail):
    shared = evidence.with_name("shared")
    evidence.rename(shared)
    logs = shared / "logs"
    (logs / "events.txt").write_text("1 actor start\n2 actor stop\n3 actor die\n4 actor destroy\n")
    ledger = logs / "uat_test/cells.jsonl"
    joinorder = json.loads(ledger.read_text(encoding="utf-8"))
    cells = [joinorder | {"benchmark": "tpch"}, joinorder, *(joinorder | row for row in tail)]
    ledger.write_text("\n".join(json.dumps(row) for row in cells))
    ledger.with_suffix(".jsonl.finalized").write_text(json.dumps({"row_count": len(cells)}))
    with pytest.raises(ValueError, match="every planned shard cell"):
        verify(shared, "doris")


def test_retry_is_not_a_fresh_measurement(evidence):
    ledger = evidence / "logs/uat_test/cells.jsonl"
    ledger.write_text(json.dumps(json.loads(ledger.read_text(encoding="utf-8")) | {"attempt": 2}), encoding="utf-8")
    (evidence / "logs/events.txt").write_text(
        "1 container start\n2 container die\n3 container stop\n4 container destroy\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="first-attempt"):
        verify(evidence, "doris")
