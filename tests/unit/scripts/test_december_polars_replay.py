import csv
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

STUDY = Path(__file__).resolve().parents[3] / "_project/analysis/polars-version-matrix/2026-12-04"
verify_study = runpy.run_path(str(STUDY / "verify_measurements.py"))["verify_study"]


def test_committed_measurements_reproduce_published_comparisons(tmp_path):
    verify_study(STUDY)
    subprocess.run(
        [
            sys.executable,
            str(STUDY.parents[3] / "scripts/analyze_version_matrix.py"),
            "--engine",
            "polars",
            "--benchmark",
            "ssb",
            "--benchmark",
            "clickbench",
            str(STUDY / "matrix-manifest.json"),
            "--qualification",
            str(STUDY.parent / "qualification.json"),
            "--output-dir",
            str(tmp_path),
        ],
        check=True,
    )
    analysis = tmp_path / "polars-version-matrix-analysis.json"
    comparisons = tmp_path / "polars-version-matrix-comparisons.csv"
    report = json.loads(analysis.read_bytes())
    assert len(report["cells"]) == 26
    assert {(c["benchmark"], c["version"], c["setup"]) for c in report["cells"] if not c["qualified"]} == {
        ("ssb", "1.35.2", "A"),
        ("ssb", "2.0.0", "B"),
    }
    with comparisons.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == report["comparison_count"] == 40
    target = ("clickbench", "1.31.0", "A", "reference")
    baseline = next(r for r in rows if (r["benchmark"], r["version"], r["setup"], r["baseline_frame"]) == target)
    assert float(baseline["median_ms"]) == pytest.approx(5374.917741, abs=1e-6)
    assert float(baseline["baseline_median_ms"]) == pytest.approx(4533.710657, abs=1e-6)
    if sys.version_info < (3, 12):
        expected_analysis = "43fd550e7d7fef3061b6ef5672733737e64b0614aa6c5537e0c9b69ace094a98"
        expected_comparisons = "5a905b8d499c020fc2a97915de0542cf9d877c0363f56d18e4181311c16ab87f"
    else:
        expected_analysis = "98cd01f3b0dc03e21c9a94c8f74a8248b394a77e6975cb42407f205c85b0049e"
        expected_comparisons = "0b1bc55dc9458f3f2e92467ffb105cde09b0a1552b6231c9da96c695de95001e"
    assert hashlib.sha256(analysis.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == expected_analysis
    assert hashlib.sha256(comparisons.read_bytes()).hexdigest() == expected_comparisons


def test_committed_analysis_matches_the_replayed_digests():
    published = STUDY.parent / "ssb-clickbench"
    analysis = (published / "polars-version-matrix-analysis.json").read_bytes().replace(b"\r\n", b"\n")
    comparisons = (published / "polars-version-matrix-comparisons.csv").read_bytes()
    assert hashlib.sha256(analysis).hexdigest() == "98cd01f3b0dc03e21c9a94c8f74a8248b394a77e6975cb42407f205c85b0049e"
    assert hashlib.sha256(comparisons).hexdigest() == "0b1bc55dc9458f3f2e92467ffb105cde09b0a1552b6231c9da96c695de95001e"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("missing", "inventory"),
        ("stale digest", "digest"),
        ("empty", "incomplete measurement"),
        ("duplicate", "duplicate"),
        ("reference rows", "pinned reference"),
        ("middle timing", "pinned measurement inventory"),
        ("final timing", "final measurements"),
        ("final rows", "final measurements"),
        ("status", "unsuccessful measurement"),
        ("revision", "query revision"),
        ("float stream", "must be nonnegative integers"),
        ("boolean stream", "must be nonnegative integers"),
        ("missing middle rows", "measurement fields"),
        ("negative middle rows", "must be nonnegative integers"),
        ("utf-16", "utf-8"),
        ("utf-8-sig", "BOM"),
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
        case "middle timing":
            next(row for row in rows if row["stream"] == 2)["ms"] += 1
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
        encoding = change if change in {"utf-16", "utf-8-sig"} else "utf-8"
        changed = json.dumps(projection).encode(encoding)
        path.write_bytes(changed)
        old_digest = hashlib.sha256(original).hexdigest()
        new_digest = hashlib.sha256(changed).hexdigest()
        inventory = study / "result-digests.tsv"
        content = inventory.read_text(encoding="utf-8")
        inventory.write_text(content.replace(old_digest, new_digest), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        verify_study(study)
