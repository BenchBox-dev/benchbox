from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit.workflows import test_omp_pin_bump_workflow as opener

pytestmark = [pytest.mark.unit, pytest.mark.medium]

lifecycle = opener.lifecycle


def test_a_harmless_develop_change_leaves_the_candidate_head_alone(lifecycle) -> None:
    checkout, state_path, environment = lifecycle
    opener.change_develop(
        lifecycle, {"unrelated.txt": "Unrelated\n", ".github/review.yml": opener.policy_text("18.13.3", "newer")}
    )
    opener.write(Path(environment["OUT_DIR"], "policy.yml"), opener.policy_text("18.16.0", "newer"))
    previous = opener.remote_head(checkout)
    result = opener.run_opener(lifecycle)
    assert result.returncode == 0, result.stderr
    assert opener.remote_head(checkout) == previous
    assert json.loads(state_path.read_text(encoding="utf-8"))["reviews"] == [f"head={previous}"]


@pytest.mark.parametrize("change", ["omp-settings", "overlay-setting", "shared-source", "conflict"])
def test_a_develop_change_the_gate_or_merge_would_refuse_refreshes_the_candidate(lifecycle, change: str) -> None:
    policy = ".github/review.yml"
    current = opener.policy_text("18.13.3", "current")
    validated = opener.policy_text("18.16.0", "current")
    if change == "omp-settings":
        files = {policy: current.replace("channel: stable", "channel: beta")}
    elif change == "overlay-setting":
        moved = ".github/other-omp-config.yml"
        files = {moved: "modelRoles: previous\n", policy: opener.policy_text("18.13.3", "current", consumer=moved)}
        validated = opener.policy_text("18.16.0", "current", consumer=moved)
    elif change == "shared-source":
        setting = "  omp_source: owner/repository\n"
        files = {policy: current.replace("omp:\n", f"{setting}omp:\n")}
        validated = validated.replace("omp:\n", f"{setting}omp:\n")
    else:
        files = {policy: current.replace("classifier:", "classifier:  # moved")}
        validated = validated.replace("classifier:", "classifier:  # moved")
    opener.assert_refreshed(lifecycle, files, validated)


@pytest.mark.parametrize("failure", ["omp-comment", "omp-duplicate", "extra-file"])
def test_a_hand_edit_is_refused_when_no_refresh_is_due(lifecycle, failure: str) -> None:
    opener.assert_refused(lifecycle, failure)
