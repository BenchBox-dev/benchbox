import hashlib
import json
import runpy
import shutil
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

STUDY = Path(__file__).resolve().parents[3] / "_project/analysis/polars-version-matrix/2026-12-04"
verify_study = runpy.run_path(str(STUDY / "verify_measurements.py"))["verify_study"]


def test_committed_measurements_reconcile_with_runner_and_reference():
    verify_study(STUDY)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("missing", "inventory"),
        ("stale digest", "digest"),
        ("empty", "incomplete measurement"),
        ("duplicate", "duplicate"),
        ("reference rows", "pinned reference"),
        ("final timing", "final measurements"),
        ("final rows", "final measurements"),
        ("status", "unsuccessful measurement"),
        ("revision", "query revision"),
        ("float stream", "must be nonnegative integers"),
        ("boolean stream", "must be nonnegative integers"),
        ("missing middle rows", "measurement fields"),
        ("negative middle rows", "must be nonnegative integers"),
    ],
)
def test_rejects_corrupted_study(tmp_path, change, reason):
    study = tmp_path / STUDY.name
    shutil.copytree(STUDY, study)
    shutil.copyfile(STUDY.parent / "qualification.json", tmp_path / "qualification.json")
    record = json.loads((study / "matrix-manifest.json").read_bytes())["records"][0]
    path = study / record["result_path"]
    original = path.read_bytes()
    projection = json.loads(original)
    rows = projection["queries"]
    match change:
        case "missing":
            path.unlink()
        case "stale digest":
            path.write_bytes(original + b"\n")
        case "empty":
            rows.clear()
        case "duplicate":
            rows[1] = rows[0]
        case "reference rows":
            rows[0]["rows"] += 1
        case "final timing":
            rows[-1]["ms"] += 1
        case "final rows":
            rows[-1]["rows"] += 1
        case "status":
            rows[0]["status"] = "FAILED"
        case "revision":
            del projection["benchmark"]["query_revisions"]
        case "float stream" | "boolean stream":
            rows[0]["stream"] = 1.0 if change == "float stream" else True
            rows[0]["rows"] += 1
        case "missing middle rows" | "negative middle rows":
            middle = next(row for row in rows if row["stream"] == 2)
            if change == "missing middle rows":
                del middle["rows"]
            else:
                middle["rows"] = -1
    if change not in {"missing", "stale digest"}:
        changed = json.dumps(projection).encode()
        path.write_bytes(changed)
        old_digest = hashlib.sha256(original).hexdigest()
        new_digest = hashlib.sha256(changed).hexdigest()
        inventory = study / "result-digests.tsv"
        content = inventory.read_text(encoding="utf-8")
        inventory.write_text(content.replace(old_digest, new_digest), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        verify_study(study)
