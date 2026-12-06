from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import build_fast_duration_baseline as baseline

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
CEILING_PATH = ROOT / "quality" / "fast-duration-ceiling.json"
MANIFEST_PATH = ROOT / "tests" / "fixtures" / "fast_tier_baseline" / "manifest.json"
MANIFEST_AT_COMMIT = "tests/fixtures/fast_tier_baseline/manifest.json"


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def manifest_run_ids(manifest: dict[str, Any]) -> list[int]:
    return sorted(run["run_id"] for run in manifest["runs"])


def anchor_problems(ceiling: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    model = manifest["speed_model"]
    problems = []
    if model["anchor_kind"] != "model" or model["anchor"] != ceiling["anchor"]:
        problems.append("the baseline is not anchored on the ceiling's anchor model")
    if manifest["ceiling_state"].get("units") != ceiling["units"]:
        problems.append("the baseline's ceiling_state units differ from the ceiling's units")
    return problems


def source_problems(ceiling: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    problems = []
    if manifest_run_ids(manifest) != ceiling["source_run_ids"]:
        problems.append("source_run_ids differ from the baseline's source runs")
    if manifest["ceiling_state"]["total_seconds"] != ceiling["baseline_sum_seconds"]:
        problems.append("baseline_sum_seconds differs from the baseline's ceiling_state.total_seconds")
    return problems


def reconcile_problems(ceiling: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    problems = anchor_problems(ceiling, manifest)
    if manifest_run_ids(manifest) == ceiling["source_run_ids"]:
        problems += source_problems(ceiling, manifest)
    return problems


def committed_ceiling_path(tmp_path: Path, **overrides: object) -> Path:
    path = tmp_path / "ceiling.json"
    path.write_text(json.dumps({**load(CEILING_PATH), **overrides}), encoding="utf-8")
    return path


def test_the_committed_ceiling_is_valid() -> None:
    ceiling = baseline.read_ceiling(CEILING_PATH)

    assert ceiling.seconds == load(CEILING_PATH)["ceiling_seconds"]
    assert ceiling.anchor == baseline.ANCHOR_MODEL


def test_the_working_tree_reconcile_passes_for_the_committed_files() -> None:
    assert reconcile_problems(load(CEILING_PATH), load(MANIFEST_PATH)) == []


def test_the_committed_ceiling_applies_to_the_committed_baseline_without_conversion() -> None:
    committed = baseline.read_sharded_baseline(MANIFEST_PATH.parent)

    assert baseline.baseline_ceiling_seconds(CEILING_PATH, committed) == load(CEILING_PATH)["ceiling_seconds"]


def git_output(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8", check=False
    )


@pytest.mark.skipif(
    sys.platform == "win32", reason="the Windows leg checks out one commit; Linux CI runs this with full history"
)
def test_the_ceiling_matches_the_baseline_it_names() -> None:
    ceiling = load(CEILING_PATH)
    commit = ceiling["baseline_commit"]
    resolved = git_output("cat-file", "-e", f"{commit}^{{commit}}")
    if resolved.returncode != 0 and git_output("rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        pytest.fail(f"this checkout is shallow and lacks {commit}; run `git fetch --unshallow`")
    assert resolved.returncode == 0, f"baseline_commit {commit} does not resolve in this repository"
    ancestry = git_output("merge-base", "--is-ancestor", commit, "HEAD")
    assert ancestry.returncode == 0, f"baseline_commit {commit} is not an ancestor of HEAD"
    shown = git_output("show", f"{commit}:{MANIFEST_AT_COMMIT}")
    assert shown.returncode == 0, f"the baseline manifest is unreadable at {commit}: {shown.stderr.strip()}"
    manifest = json.loads(shown.stdout)

    assert anchor_problems(ceiling, manifest) == []
    assert source_problems(ceiling, manifest) == []


def paired_ceiling_and_manifest() -> tuple[dict[str, Any], dict[str, Any]]:
    manifest = load(MANIFEST_PATH)
    ceiling = {
        **load(CEILING_PATH),
        "source_run_ids": manifest_run_ids(manifest),
        "baseline_sum_seconds": manifest["ceiling_state"]["total_seconds"],
    }
    assert reconcile_problems(ceiling, manifest) == []
    return ceiling, manifest


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        ("sum", "baseline_sum_seconds differs"),
        ("anchor", "anchored on"),
        ("units", "units differ"),
    ],
)
def test_the_working_tree_reconcile_rejects_a_baseline_edited_alone(edit: str, expected: str) -> None:
    ceiling, manifest = paired_ceiling_and_manifest()
    if edit == "sum":
        manifest["ceiling_state"]["total_seconds"] += 1.0
    elif edit == "anchor":
        manifest["speed_model"]["anchor"] = "other cpu"
    else:
        manifest["ceiling_state"]["units"] = "anchor model other cpu"

    assert any(expected in problem for problem in reconcile_problems(ceiling, manifest))


@pytest.mark.parametrize("edit", ["sum", "anchor", "units"])
def test_the_working_tree_reconcile_rejects_a_ceiling_edited_alone(edit: str) -> None:
    ceiling, manifest = paired_ceiling_and_manifest()
    if edit == "sum":
        ceiling["baseline_sum_seconds"] += 1.0
    elif edit == "anchor":
        ceiling["anchor"] = "other cpu"
    else:
        ceiling["units"] = "anchor model other cpu"

    assert reconcile_problems(ceiling, manifest)


def test_a_ceiling_whose_sum_is_edited_alone_also_fails_the_formula(tmp_path: Path) -> None:
    path = committed_ceiling_path(tmp_path, baseline_sum_seconds=load(CEILING_PATH)["baseline_sum_seconds"] + 100)

    with pytest.raises(baseline.BaselineError, match="rounded up"):
        baseline.read_ceiling(path)


def test_the_working_tree_reconcile_accepts_a_refresh_onto_other_source_runs() -> None:
    manifest = load(MANIFEST_PATH)
    manifest["runs"] = [{**run, "run_id": run["run_id"] + 1_000_000} for run in manifest["runs"]]
    manifest["ceiling_state"]["total_seconds"] += 250.0

    assert reconcile_problems(load(CEILING_PATH), manifest) == []


def test_the_working_tree_reconcile_rejects_a_refresh_that_changes_the_anchor() -> None:
    manifest = load(MANIFEST_PATH)
    manifest["runs"] = [{**run, "run_id": run["run_id"] + 1_000_000} for run in manifest["runs"]]
    manifest["speed_model"] = {**manifest["speed_model"], "anchor": "median", "anchor_kind": "median"}

    assert reconcile_problems(load(CEILING_PATH), manifest)
