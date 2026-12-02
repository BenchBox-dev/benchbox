from __future__ import annotations

import functools
import re
from pathlib import Path

import pytest

from scripts import release_artifact_consumer as consumer

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROOT = Path(__file__).resolve().parents[3]

NOT_CARRIED = {
    "tests/integration/worktree/batch_loop_support.py": "builds a scratch repository from fixtures",
    "tests/unit/scripts/test_changelog_fragments.py": "tests the changelog fragment script",
    "tests/unit/scripts/test_changelog_gate_cli.py": "tests the changelog gate script",
    "tests/unit/scripts/test_comment_policy.py": "tests the comment-policy scripts",
    "tests/unit/scripts/test_generator_volume_gate.py": "tests the generator volume gate script",
    "tests/unit/scripts/test_heavy_tier_needed.py": "tests the heavy-tier selector",
    "tests/unit/scripts/test_inert_paths.py": "checks every tracked path of the tree against the inert manifest",
    "tests/unit/scripts/batch_loop_world.py": "a batch-loop fixture; passes unchanged against the carried files on a v0.5.1 tree",
    "tests/unit/scripts/test_agent_instruction_audit.py": "audits agent instructions; passes unchanged on a v0.5.1 tree",
    "tests/unit/scripts/test_batch_integration.py": "tests batch integration; passes unchanged on a v0.5.1 tree",
    "tests/unit/scripts/test_dev_loop_pr_metrics.py": "tests the metrics script; passes unchanged on a v0.5.1 tree",
    "tests/unit/scripts/test_make_timing.py": "tests the timing recorder; passes unchanged against the carried wrapper",
    "tests/unit/scripts/test_release_line_carried_tests.py": "tests the carry declarations themselves",
    "tests/unit/scripts/test_release_line_carried_tests_medium.py": "tests the carry declarations themselves",
    "tests/unit/scripts/test_release_line_landing_tooling.py": "tests the creation commit",
    "tests/unit/scripts/test_check_suites.py": "also exercises green_unmerged_sweep.py, which the line keeps; passes unchanged against the carried check_suites.py on a v0.5.1 tree",
    "tests/unit/scripts/test_trunk_red_disarm.py": "tests trunk_red_disarm.py, which the line keeps; passes unchanged against the carried trunk_revert.py on a v0.5.1 tree",
    "tests/unit/workflows/test_sqlglot_delivery_workflow.py": "tests a workflow the line keeps",
    "tests/unit/scripts/test_sqlglot_delivery.py": "tests the sqlglot delivery script, which the line keeps",
    "tests/unit/test_agent_write_preflight.py": "reads the line's own agent documents",
    "tests/integration/worktree/test_worktree_lifecycle_metadata.py": "tests the worktree lifecycle script through the line's Makefile; passes unchanged on a v0.5.1 tree",
    "tests/unit/scripts/test_worktree_session_ownership.py": "tests worktree ownership; passes unchanged against the carried script on a v0.5.1 tree",
    "tests/unit/test_primary_clone_write_guard.py": "tests the write guard, which the line keeps; passes unchanged against the carried script on a v0.5.1 tree",
    "tests/unit/test_standardized_test_commands.py": "tests the standard test commands; passes unchanged on a v0.5.1 tree",
    "tests/unit/workflows/test_ci_text_edit_refresh_workflow.py": "tests a workflow the line keeps",
    "tests/unit/workflows/test_ci_windows_pr_leg.py": "tests a workflow the line keeps",
    "tests/unit/workflows/test_pr_hold_workflow.py": "tests a workflow the line keeps",
    "tests/unit/workflows/test_release_v2_workflow_reuse_step.py": "tests a workflow the line keeps",
    "tests/unit/scripts/test_preflight_targets.py": "tests the preflight selector",
    "tests/unit/scripts/test_release_flow.py": "tests the release flow script",
    "tests/unit/scripts/test_release_maintenance_admission.py": "tests the creation and admission scripts",
    "tests/unit/scripts/test_soundness_merge_digest.py": "tests the merge digest script",
    "tests/unit/scripts/test_soundness_merge_digest_dispatch.py": "tests the merge digest dispatch",
    "tests/unit/test_cloud_builder_scripts.py": "tests the cloud builder scripts",
    "tests/unit/workflows/test_batch_loop_e2e_workflow.py": "tests the batch-loop workflow",
    "tests/unit/workflows/test_ci_changelog_gate.py": "tests the changelog gate workflow",
    "tests/unit/workflows/test_omp_pin_bump_workflow.py": "tests the pin-bump workflow",
    "tests/unit/workflows/test_omp_pin_watch_workflow.py": "tests the pin-watch workflow",
}


def _carried_names() -> set[str]:
    names = {Path(path).name for path in (*consumer.CREATION_REVIEW_PATHS, *consumer.CREATION_LANDING_PATHS)}
    workflows = (path for path in (ROOT / ".github" / "workflows").iterdir() if path.is_file())
    names.update(
        path.name for path in workflows if consumer.CREATION_REVIEW_WORKFLOW.fullmatch(f".github/workflows/{path.name}")
    )
    return names


@functools.cache
def _referencing_tests_cached() -> frozenset[str]:
    names = _carried_names()
    stems = {Path(name).stem for name in names if name.endswith(".py")}
    pattern = re.compile(
        "|".join(
            [
                *(rf"(?<![\w.-]){re.escape(name)}(?![\w-])" for name in sorted(names)),
                *(rf"[\"']{re.escape(stem)}[\"']" for stem in sorted(stems)),
            ]
        )
    )
    needles = tuple(sorted({*stems, *(name for name in names if not name.endswith(".py"))}))
    found = set()
    for path in (ROOT / "tests").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(needle in text for needle in needles) and pattern.search(text):
            found.add(path.relative_to(ROOT).as_posix())
    return frozenset(found)


def _referencing_tests() -> set[str]:
    return set(_referencing_tests_cached())


def test_every_test_that_names_a_carried_file_is_carried_or_declared_unrelated() -> None:
    carried_tests = set(consumer.CREATION_REVIEW_TESTS) | set(consumer.CREATION_LANDING_TESTS)
    unclassified = _referencing_tests() - carried_tests - set(NOT_CARRIED)
    assert not unclassified, (
        f"{sorted(unclassified)} name a file a release line carries from develop; add each to "
        "CREATION_REVIEW_TESTS in scripts/release_artifact_consumer.py when it pins that file's content, "
        "or to NOT_CARRIED here when its subject is something else"
    )
