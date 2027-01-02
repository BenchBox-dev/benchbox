from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.check_make_targets as make_targets
from tests.utilities import batch_evidence as fx

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import pr_landing as landing

HEAD = "a" * 40
OTHER = "b" * 40


class FakeRun:
    def __init__(self, responses: list[tuple[int, object]]) -> None:
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        rc, payload = self.responses.pop(0)
        return rc, payload if isinstance(payload, str) else json.dumps(payload)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "T"],
        ["config", "commit.gpgsign", "false"],
    ):
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)
    (path / "f.txt").write_text("v1")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    bare = path.parent / (path.name + "-origin.git")
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "branch", "--set-upstream-to=origin/main", "main"], cwd=path, check=True, capture_output=True
    )
    return path


def _identity(repo: Path, head: str = HEAD, base: str | None = None) -> landing.GitIdentity:
    return landing.GitIdentity(
        repo=str(repo),
        repository="o/r",
        branch="feat/x",
        worktree=str(repo),
        head=head,
        base=base or head,
        upstream="origin/main",
    )


def _green_checks(head: str = HEAD) -> list[dict]:
    return [
        {
            "name": name,
            "head_sha": head,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-09-08T00:00:00Z",
        }
        for name in landing.REQUIRED_CONTEXTS
    ]


def _evidence(head: str = HEAD, **over: object) -> landing.ReadyEvidence:
    base: dict[str, object] = {
        "expected_head": head,
        "review_decision": "APPROVED",
        "dispositions_complete": True,
        "check_runs": _green_checks(head),
    }
    base.update(over)
    return landing.ReadyEvidence(**base)


def test_resolve_pr_refuses_cross_branch_match() -> None:
    run = FakeRun([(0, [{"number": 9, "headRefName": "feat/other", "headRefOid": HEAD}])])
    with pytest.raises(landing.WrongPR):
        landing.resolve_pr(run, "o/r", "feat/x")


def test_resolve_pr_returns_none_when_absent() -> None:
    assert landing.resolve_pr(FakeRun([(0, [])]), "o/r", "feat/x") is None


def test_withdraw_disables_and_reverifies() -> None:
    run = FakeRun(
        [
            (0, {"number": 3, "state": "OPEN", "autoMergeRequest": {"id": "x"}, "labels": []}),
            (0, {}),
            (0, {"autoMergeRequest": None}),
        ]
    )
    assert landing.withdraw_readiness(run, "o/r", 3)["verified"] is True


def test_withdraw_on_merged_pr_stops_with_race() -> None:
    run = FakeRun([(0, {"number": 3, "state": "MERGED"})])
    with pytest.raises(landing.MergedRace):
        landing.withdraw_readiness(run, "o/r", 3)


def test_withdraw_never_touches_hold_labels() -> None:
    run = FakeRun(
        [(0, {"number": 3, "state": "OPEN", "autoMergeRequest": None, "labels": [{"name": "no-auto-merge"}]})]
    )
    landing.withdraw_readiness(run, "o/r", 3)
    joined = [" ".join(call) for call in run.calls]
    assert not any("add-label" in c or "remove-label" in c or "--label" in c for c in joined)


def test_ready_all_green(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert landing.ready_failures(_identity(repo, head), head, _evidence(head), repo) == []


def test_ready_allows_empty_review_decision_for_non_soundness_pr(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("documentation")
    subprocess.run(["git", "add", "docs/note.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "docs"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    evidence = _evidence(head, review_decision="")

    assert landing.ready_failures(_identity(repo, head, base), head, evidence, repo) == []


def _soundness_head(tmp_path: Path) -> tuple[Path, str, str]:
    repo = _repo(tmp_path / "r")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "publication").mkdir()
    (repo / "publication" / "ledger-seed.json").write_text("{}")
    subprocess.run(["git", "add", "publication/ledger-seed.json"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "soundness"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo, base, head


@pytest.mark.parametrize("decision", ["", "APPROVED"])
def test_ready_accepts_a_soundness_pr_when_the_review_gate_passed(tmp_path: Path, decision: str) -> None:
    repo, base, head = _soundness_head(tmp_path)
    evidence = _evidence(head, review_decision=decision, review_gate_state="success")

    assert landing.ready_failures(_identity(repo, head, base), head, evidence, repo) == []


@pytest.mark.parametrize("state", [None, "pending", "failure", "error"])
def test_ready_refuses_a_soundness_pr_without_a_passing_review_gate(tmp_path: Path, state: str | None) -> None:
    repo, base, head = _soundness_head(tmp_path)
    evidence = _evidence(head, review_decision="", review_gate_state=state)

    failures = landing.ready_failures(_identity(repo, head, base), head, evidence, repo)

    assert any("review-gate" in failure for failure in failures)


def test_ready_ignores_the_review_gate_for_a_non_soundness_pr(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    assert landing.ready_failures(_identity(repo, head), head, _evidence(head, review_gate_state=None), repo) == []


def test_ready_still_refuses_a_soundness_pr_with_requested_changes_despite_a_passing_gate(tmp_path: Path) -> None:
    repo, base, head = _soundness_head(tmp_path)
    evidence = _evidence(head, review_decision="CHANGES_REQUESTED", review_gate_state="success")

    failures = landing.ready_failures(_identity(repo, head, base), head, evidence, repo)

    assert any("CHANGES_REQUESTED" in failure for failure in failures)


def test_start_identity_is_persisted_and_consumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "r")
    identity = _identity(repo, HEAD)
    monkeypatch.setenv("BENCHBOX_PR_LANDING_DIR", str(tmp_path / "landing-state"))
    path = landing.record_start_identity(repo, identity.branch, identity, {"number": 3, "id": "PR_3"})

    assert path.is_file()
    assert landing.require_start_identity(repo, identity, identity.branch, pr_number=3)["schema"] == (
        landing.START_RECORD_SCHEMA
    )
    identity.head = OTHER
    with pytest.raises(landing.LandingError, match="changed after start"):
        landing.require_start_identity(repo, identity, identity.branch, pr_number=3, require_unchanged_head=True)


def test_ready_rejects_late_review_unpublished_and_stale_checks(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "late.txt").write_text("review feedback arriving")
    failures = landing.ready_failures(
        _identity(repo, head),
        head,
        _evidence(
            head, review_decision="CHANGES_REQUESTED", dispositions_complete=False, check_runs=_green_checks(OTHER)
        ),
        repo,
    )
    assert any("unpublished work" in f for f in failures)
    assert any("CHANGES_REQUESTED" in f for f in failures)
    assert any("dispositions" in f for f in failures)
    assert any("not expected head" in f for f in failures)


def test_ready_keeps_the_hold_label_on_a_soundness_pr_whose_review_gate_passed(tmp_path: Path) -> None:
    repo, base, head = _soundness_head(tmp_path)
    failures = landing.ready_failures(
        _identity(repo, head, base),
        head,
        _evidence(head, hold_labels=["no-auto-merge"], review_gate_state="success"),
        repo,
    )
    assert any("no-auto-merge" in f for f in failures)


def test_enqueue_refuses_moved_head() -> None:
    run = FakeRun([])
    with pytest.raises(landing.LandingError, match="moved"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, OTHER)
    assert run.calls == []


@pytest.fixture(autouse=True)
def combined_tree_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    import pr_combined_tree
    import pr_stale_base

    monkeypatch.setattr(pr_combined_tree, "combined_tree_refusals", lambda *_args: [])
    monkeypatch.setattr(pr_stale_base, "stale_base_refusals", lambda *_args: [])


LIVE_PR = {"number": 3, "headRefOid": HEAD, "title": "fix: x", "body": "States what changed."}


def test_enqueue_refuses_when_the_combined_tree_gate_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    import pr_combined_tree

    seen: list[tuple] = []

    def refuse(*args: object) -> list[str]:
        seen.append(args)
        return ["develop moved a datagen path; run make pr-refresh"]

    monkeypatch.setattr(pr_combined_tree, "combined_tree_refusals", refuse)
    run = FakeRun([(0, LIVE_PR), (0, "")])
    with pytest.raises(landing.LandingError, match="run make pr-refresh"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)
    assert seen[0][1:] == ("o/r", 3, HEAD, "develop")
    assert all("--auto" not in call for call in run.calls)


def test_enqueue_compares_a_release_line_pr_with_its_fetched_base(monkeypatch: pytest.MonkeyPatch) -> None:
    import pr_combined_tree

    full = {**LIVE_PR, "baseRefName": "release/0.6.x", "headRefName": "x", "labels": [], "id": "n"}
    seen: list[str] = []
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> tuple[int, str]:
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            fields = cmd[cmd.index("--json") + 1].split(",")
            return 0, json.dumps({key: full[key] for key in fields if key in full})
        return 0, ""

    monkeypatch.setattr(pr_combined_tree, "combined_tree_refusals", lambda *args: seen.append(args[-1]) or [])
    assert landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)["enqueued"] is True
    assert seen == ["release/0.6.x"]


def test_enqueue_arms_on_stable_head() -> None:
    run = FakeRun([(0, LIVE_PR), (0, ""), (0, "x.py\n"), (0, "")])
    assert landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)["enqueued"] is True
    assert "--auto" in run.calls[-1]


def test_enqueue_never_merges_a_change_to_the_results_policy() -> None:
    run = FakeRun([(0, LIVE_PR), (0, ""), (0, f"x.py\n{landing.RESULTS_POLICY}\n")])
    with pytest.raises(landing.LandingError, match="make pr-arm PR=3 WAIT=60"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)
    assert all("merge" not in call for call in run.calls)


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("fix: x", "States what changed.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_\n\nMore."),
        ("🤖 Generated with [Claude Code](https://claude.com/claude-code)", "States what changed."),
    ],
)
def test_enqueue_refuses_a_pr_whose_text_carries_an_agent_attribution(title: str, body: str) -> None:
    run = FakeRun([(0, {**LIVE_PR, "title": title, "body": body})])
    with pytest.raises(landing.LandingError, match="prohibited agent or service attribution"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)
    assert all("--auto" not in call for call in run.calls)


def test_enqueue_arms_a_pr_whose_body_ends_with_the_cloud_proxy_footer() -> None:
    body = "States what changed.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_\n"
    run = FakeRun([(0, {**LIVE_PR, "body": body}), (0, ""), (0, "x.py\n"), (0, "")])
    assert landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)["enqueued"] is True


def test_followup_roundtrip_and_resume(tmp_path: Path) -> None:
    state = landing.FollowupState(
        owner="o", session="s", scope="pr", pr=1, head=HEAD, phase="queue", next_action="watch queue"
    )
    path = landing.record_followup(tmp_path, "k", state)
    assert path.is_file()
    assert landing.resume_followup(landing.load_followup(tmp_path, "k")) == {
        "status": "queue",
        "next_action": "watch queue",
    }
    assert landing.load_followup(tmp_path, "missing") is None


def test_followup_legacy_record_migrates_once_and_loads_idempotently(tmp_path: Path) -> None:
    state = landing.FollowupState(
        owner="owner",
        session="legacy-session",
        scope="pr",
        head=HEAD,
        attempts=1,
        reentries=1,
        phase="queue",
        next_action="watch queue",
    )
    legacy_path = landing._legacy_followup_path(tmp_path, "legacy/key")
    legacy_path.write_text(json.dumps(landing.asdict(state)), encoding="utf-8")
    canonical_path = landing.followup_path(tmp_path, "legacy/key")

    loaded = landing.load_followup(tmp_path, "legacy/key")
    assert loaded == state
    assert canonical_path.is_file()
    assert not legacy_path.exists()
    migrated_bytes = canonical_path.read_bytes()

    assert landing.load_followup(tmp_path, "legacy/key") == state
    assert canonical_path.read_bytes() == migrated_bytes
    assert list(tmp_path.glob("*.json")) == [canonical_path]


def test_followup_legacy_migration_preserves_budget_and_state_on_rerecord(tmp_path: Path) -> None:
    legacy_state = landing.FollowupState(
        owner="owner",
        session="legacy-session",
        scope="pr",
        attempts=1,
        reentries=1,
        phase="queue",
        next_action="watch queue",
    )
    legacy_path = landing._legacy_followup_path(tmp_path, "legacy-key")
    legacy_path.write_text(json.dumps(landing.asdict(legacy_state)), encoding="utf-8")

    path = landing.record_followup(
        tmp_path,
        "legacy-key",
        landing.FollowupState(
            owner="owner",
            session="new-session",
            scope="pr",
            attempts=1,
            reentries=1,
            phase="queue",
            next_action="renew claim",
        ),
    )
    loaded = landing.load_followup(tmp_path, "legacy-key")
    assert path == landing.followup_path(tmp_path, "legacy-key")
    assert loaded is not None
    assert loaded.owner == "owner"
    assert loaded.attempts == 1
    assert loaded.reentries == 1
    assert loaded.phase == "queue"
    assert loaded.next_action == "renew claim"
    assert not legacy_path.exists()


def test_followup_legacy_migration_consumes_safe_name_collision_without_duplicate(tmp_path: Path) -> None:
    state = landing.FollowupState(owner="owner", session="s1", scope="pr", next_action="first")
    legacy_path = landing._legacy_followup_path(tmp_path, "a/b")
    legacy_path.write_text(json.dumps(landing.asdict(state)), encoding="utf-8")

    landing.load_followup(tmp_path, "a/b")
    assert landing.load_followup(tmp_path, "a_b") is None

    landing.record_followup(tmp_path, "a_b", landing.FollowupState(owner="owner", session="s2", scope="pr"))
    assert landing.followup_path(tmp_path, "a/b") != landing.followup_path(tmp_path, "a_b")
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_consume_retry_migrates_legacy_budget_to_canonical_path(tmp_path: Path) -> None:
    state = landing.FollowupState(owner="owner", session="s", scope="pr", head=HEAD)
    legacy_path = landing._legacy_followup_path(tmp_path, "retry-key")
    legacy_path.write_text(json.dumps(landing.asdict(state)), encoding="utf-8")

    assert landing.consume_retry(tmp_path, "retry-key", "rerun", HEAD)["allowed"] is True
    loaded = landing.load_followup(tmp_path, "retry-key")
    assert loaded is not None
    assert loaded.attempts == 1
    assert landing.followup_path(tmp_path, "retry-key").is_file()
    assert not legacy_path.exists()


def test_followup_keys_with_same_safe_name_remain_distinct(tmp_path: Path) -> None:
    first = landing.FollowupState(owner="o", session="s1", scope="pr", next_action="first")
    second = landing.FollowupState(owner="o", session="s2", scope="pr", next_action="second")
    landing.record_followup(tmp_path, "a/b", first)
    landing.record_followup(tmp_path, "a_b", second)

    assert landing.followup_path(tmp_path, "a/b") != landing.followup_path(tmp_path, "a_b")
    assert landing.load_followup(tmp_path, "a/b").session == "s1"
    assert landing.load_followup(tmp_path, "a_b").session == "s2"


def test_followup_never_reports_done_from_emptiness() -> None:
    assert landing.resume_followup(landing.FollowupState(owner="o", session="s", scope="pr"))["status"] == "unknown"
    assert landing.resume_followup(landing.FollowupState(owner="o", session="s", scope="pr", terminal="merged")) == {
        "status": "merged",
        "next_action": "",
    }


def test_retry_bounds() -> None:
    state = landing.FollowupState(owner="o", session="s", scope="pr", head=HEAD)
    assert landing.allow_retry(state, "rerun", HEAD)["allowed"] is True
    assert landing.allow_retry(state, "rerun", OTHER)["allowed"] is False
    assert landing.allow_retry(state, "requeue", HEAD)["allowed"] is True
    spent = landing.FollowupState(owner="o", session="s", scope="pr", head=HEAD, attempts=1, reentries=1)
    assert landing.allow_retry(spent, "rerun", HEAD)["allowed"] is False
    assert landing.allow_retry(spent, "requeue", HEAD)["allowed"] is False


def test_resolve_pr_rejects_non_list_payload() -> None:
    with pytest.raises(landing.LandingError, match="non-list"):
        landing.resolve_pr(FakeRun([(0, {"message": "ok"})]), "o/r", "feat/x")


def test_followup_coerce_refuses_missing_owner(tmp_path: Path) -> None:
    with pytest.raises(landing.LandingError, match="owner"):
        landing.coerce_followup({"session": "s", "scope": "pr"})
    with pytest.raises(landing.LandingError, match="object"):
        landing.coerce_followup([])
    assert landing.load_followup(tmp_path, "absent") is None


def _batch_followup(**over: object) -> landing.FollowupState:
    values: dict[str, object] = {
        "owner": "integrator",
        "session": "session-1",
        "scope": "batch",
        "phase": "member-closeout",
        "next_action": "record member-b receipt",
        "batch_id": "batch-1",
        "owner_generation": "a" * 32,
        "integrator": "integrator",
        "integration_head": HEAD,
        "members": ["member-a", "member-b"],
        "pending_worker_heads": {"member-b": OTHER},
        "accepted_receipts": {
            "member-a": {
                "receipt_id": "receipt-a",
                "batch_id": "batch-1",
                "owner_generation": "a" * 32,
                "member_id": "member-a",
                "accepted_head": HEAD,
                "integration_head": HEAD,
            }
        },
    }
    values.update(over)
    return landing.FollowupState(**values)


def test_followup_batch_roundtrip_preserves_members_and_final_pr(tmp_path: Path) -> None:
    state = _batch_followup(
        final_pr={"number": 41, "node_id": "PR_node_41", "head": HEAD},
        next_action="watch native merge queue",
        phase="queue",
    )
    landing.record_followup(tmp_path, "batch-1", state)
    loaded = landing.load_followup(tmp_path, "batch-1")
    assert loaded is not None
    assert loaded.batch_id == "batch-1"
    assert loaded.members == ["member-a", "member-b"]
    assert loaded.pending_worker_heads == {"member-b": OTHER}
    assert set(loaded.accepted_receipts or {}) == {"member-a"}
    assert landing.resume_followup(loaded) == {"status": "queue", "next_action": "watch native merge queue"}


@pytest.mark.parametrize(
    "state",
    [
        _batch_followup(members=[]),
        _batch_followup(members=["member-a", "member-a"]),
        _batch_followup(pending_worker_heads={"unknown": HEAD}),
        _batch_followup(final_pr={"number": 41, "node_id": "PR_node_41", "head": OTHER}),
    ],
)
def test_followup_batch_rejects_invalid_members_workers_and_final_binding(
    tmp_path: Path, state: landing.FollowupState
) -> None:
    with pytest.raises(landing.LandingError):
        landing.record_followup(tmp_path, "batch-1", state)


def test_followup_rejects_unknown_state_field() -> None:
    with pytest.raises(landing.LandingError, match="unknown fields"):
        landing.coerce_followup({"owner": "o", "session": "s", "scope": "pr", "surprise": True})


def test_followup_partial_batch_cannot_claim_merged(tmp_path: Path) -> None:
    state = _batch_followup(terminal="merged", next_action="")
    landing.record_followup(tmp_path, "batch-1", state)
    loaded = landing.load_followup(tmp_path, "batch-1")
    assert loaded is not None
    result = landing.resume_followup(loaded)
    assert result["status"] == "incomplete"
    assert result["missing_members"] == ["member-b"]
    assert "member-b" in result["next_action"]


def test_followup_rerecord_does_not_lose_accepted_member_or_final_pr(tmp_path: Path) -> None:
    complete = _batch_followup(
        accepted_receipts={
            "member-a": {
                "receipt_id": "receipt-a",
                "batch_id": "batch-1",
                "owner_generation": "a" * 32,
                "member_id": "member-a",
                "accepted_head": HEAD,
                "integration_head": HEAD,
            },
            "member-b": {
                "receipt_id": "receipt-b",
                "batch_id": "batch-1",
                "owner_generation": "a" * 32,
                "member_id": "member-b",
                "accepted_head": OTHER,
                "integration_head": HEAD,
            },
        },
        final_pr={"number": 41, "node_id": "PR_node_41", "head": HEAD},
        terminal="merged",
        next_action="",
        phase="queue",
    )
    landing.record_followup(tmp_path, "batch-1", complete)
    landing.record_followup(
        tmp_path,
        "batch-1",
        landing.FollowupState(
            owner="integrator",
            session="session-2",
            scope="batch",
            phase="queue",
            next_action="re-verify final PR",
        ),
    )
    loaded = landing.load_followup(tmp_path, "batch-1")
    assert loaded is not None
    assert loaded.owner_generation == "a" * 32
    assert loaded.integrator == "integrator"
    assert loaded.integration_head == HEAD
    assert loaded.members == ["member-a", "member-b"]
    assert loaded.pending_worker_heads == {"member-b": OTHER}
    assert set(loaded.accepted_receipts or {}) == {"member-a", "member-b"}
    assert loaded.final_pr == complete.final_pr
    assert loaded.terminal == "merged"


def test_followup_explicit_pending_map_replaces_and_updates_worker_heads(tmp_path: Path) -> None:
    landing.record_followup(
        tmp_path,
        "batch-1",
        _batch_followup(pending_worker_heads={"member-a": HEAD, "member-b": OTHER}),
    )
    landing.record_followup(
        tmp_path,
        "batch-1",
        _batch_followup(pending_worker_heads={"member-a": OTHER}),
    )
    loaded = landing.load_followup(tmp_path, "batch-1")
    assert loaded is not None
    assert loaded.pending_worker_heads == {"member-a": OTHER}


def test_followup_partial_update_rejects_integration_head_change(tmp_path: Path) -> None:
    landing.record_followup(
        tmp_path,
        "batch-1",
        _batch_followup(final_pr={"number": 41, "node_id": "PR_node_41", "head": HEAD}),
    )
    with pytest.raises(landing.LandingError, match="immutable integration_head"):
        landing.record_followup(
            tmp_path,
            "batch-1",
            _batch_followup(
                integration_head=OTHER,
                accepted_receipts={
                    "member-a": {
                        "receipt_id": "receipt-a-new",
                        "batch_id": "batch-1",
                        "owner_generation": "a" * 32,
                        "member_id": "member-a",
                        "accepted_head": HEAD,
                        "integration_head": OTHER,
                    }
                },
            ),
        )
    loaded = landing.load_followup(tmp_path, "batch-1")
    assert loaded is not None
    assert loaded.integration_head == HEAD
    assert loaded.final_pr == {"number": 41, "node_id": "PR_node_41", "head": HEAD}


def test_followup_later_binds_an_integration_head(tmp_path: Path) -> None:
    landing.record_followup(tmp_path, "batch-1", _batch_followup(integration_head=None, accepted_receipts=None))
    landing.record_followup(
        tmp_path,
        "batch-1",
        landing.FollowupState(owner="integrator", session="session-2", scope="batch", integration_head=HEAD),
    )
    loaded = landing.load_followup(tmp_path, "batch-1")
    assert loaded is not None
    assert loaded.integration_head == HEAD
    assert loaded.members == ["member-a", "member-b"]
    assert loaded.pending_worker_heads == {"member-b": OTHER}


def test_followup_partial_update_rejects_accepted_receipt_replacement(tmp_path: Path) -> None:
    landing.record_followup(tmp_path, "batch-1", _batch_followup())
    with pytest.raises(landing.LandingError, match="cannot replace the accepted receipt"):
        landing.record_followup(
            tmp_path,
            "batch-1",
            _batch_followup(
                accepted_receipts={
                    "member-a": {
                        "receipt_id": "receipt-a-replaced",
                        "batch_id": "batch-1",
                        "owner_generation": "a" * 32,
                        "member_id": "member-a",
                        "accepted_head": HEAD,
                        "integration_head": HEAD,
                    }
                }
            ),
        )


@pytest.mark.parametrize("field", ["due_at", "claim_expires_at"])
def test_followup_rejects_timezone_naive_persisted_time(field: str) -> None:
    state = landing.FollowupState(
        owner="o",
        session="s",
        scope="pr",
        next_action="watch queue",
        **{field: "2020-01-01T00:00:00"},
    )
    with pytest.raises(landing.LandingError, match="explicit timezone"):
        landing.resume_followup(state)


def test_followup_expired_claim_is_explicitly_owned() -> None:
    state = landing.FollowupState(
        owner="o",
        session="s",
        scope="pr",
        next_action="watch queue",
        claim_expires_at="2020-01-01T00:00:00Z",
    )
    assert landing.resume_followup(state) == {
        "status": "claim-expired",
        "next_action": "renew or explicitly transfer the expired claim before continuing",
    }


def test_followup_blocked_reason_remains_the_owned_next_action() -> None:
    state = landing.FollowupState(
        owner="o",
        session="s",
        scope="batch",
        phase="blocked",
        blocked_reason="conflict-resolution-failed",
        next_action="preserve the conflict commit and ask the integrator to resolve it",
    )
    assert landing.resume_followup(state) == {
        "status": "blocked",
        "reason": "conflict-resolution-failed",
        "next_action": "preserve the conflict commit and ask the integrator to resolve it",
    }


def test_enqueue_arms_with_match_head_commit() -> None:
    run = FakeRun([(0, LIVE_PR), (0, ""), (0, "x.py\n"), (0, "")])
    assert landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)["enqueued"] is True
    assert "--match-head-commit" in run.calls[-1]
    assert HEAD in run.calls[-1]


def test_enqueue_refuses_a_gate_evaluation_that_cannot_run_without_arming() -> None:
    run = FakeRun([(0, LIVE_PR), (2, "theseus: the verified Theseus install was refused")])
    with pytest.raises(landing.LandingError, match="failed \\(exit 2\\)"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)
    assert all("--auto" not in call for call in run.calls)


def test_enqueue_refuses_a_gate_evaluation_that_does_not_pass_without_arming() -> None:
    run = FakeRun([(0, LIVE_PR), (3, "review-gate: waiting for omp bump evidence")])
    with pytest.raises(landing.LandingError, match="does not pass"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD)
    assert all("--auto" not in call for call in run.calls)


def test_bound_withdraw_refuses_foreign_pr() -> None:
    owned = [{"number": 7, "headRefName": "feat/x", "headRefOid": HEAD}]
    run = FakeRun([(0, owned)])
    with pytest.raises(landing.WrongPR, match="owns PR #7"):
        landing.bound_withdraw(run, "o/r", "feat/x", 9)
    assert all("disable-auto" not in " ".join(c) for c in run.calls)


def test_bound_withdraw_allows_pre_pr_explicit_number() -> None:
    run = FakeRun(
        [
            (0, []),
            (0, {"number": 9, "state": "OPEN", "autoMergeRequest": {"enabledAt": "t"}, "labels": []}),
            (0, ""),
            (0, {"autoMergeRequest": None}),
        ]
    )
    assert landing.bound_withdraw(run, "o/r", "feat/new", 9)["withdrew"] == "auto-merge"


def test_record_followup_refuses_cross_owner_overwrite(tmp_path: Path) -> None:
    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s", scope="pr"))
    with pytest.raises(landing.LandingError, match="owned by 'o'"):
        landing.record_followup(tmp_path, "k", landing.FollowupState(owner="r", session="t", scope="pr"))
    same = landing.FollowupState(owner="o", session="s2", scope="pr")
    landing.record_followup(tmp_path, "k", same)
    assert landing.load_followup(tmp_path, "k").session == "s2"


def test_consume_retry_persists_spent_budget(tmp_path: Path) -> None:
    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s", scope="pr", head=HEAD))
    assert landing.consume_retry(tmp_path, "k", "rerun", HEAD)["allowed"] is True
    second = landing.consume_retry(tmp_path, "k", "rerun", HEAD)
    assert second["allowed"] is False and "exhausted" in second["reason"]


def _live_check_records(head: str, conclusion: str = "success") -> list[dict]:
    return [
        {
            "id": 1000 + index,
            "name": name,
            "conclusion": conclusion,
            "head_sha": head,
            "status": "completed",
            "started_at": "2026-09-08T19:00:00Z",
            "details_url": f"https://github.com/o/r/actions/runs/{2000 + index}/job/{3000 + index}",
            "check_suite": {"id": 4000 + index},
        }
        for index, name in enumerate(landing.REQUIRED_CONTEXTS)
    ]


def _lines(records: list[dict]) -> str:
    return "\n".join(json.dumps(record) for record in records)


def _ruleset_contexts() -> str:
    return "\n".join([*landing.REQUIRED_CONTEXTS, "review"])


def _live_checks_payload(head: str, conclusion: str = "success") -> str:
    return _lines(_live_check_records(head, conclusion))


def _live_pr(head: str, decision: str = "APPROVED", labels: list[dict] | None = None) -> dict:
    return {
        "number": 3,
        "headRefName": "feat/x",
        "headRefOid": head,
        "labels": labels or [],
        "reviewDecision": decision,
    }


def test_verify_evidence_live_accepts_fresh_evidence() -> None:
    run = FakeRun([(0, _live_checks_payload(HEAD)), (0, _ruleset_contexts()), (0, _live_threads())])
    landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def test_verify_evidence_live_refuses_stale_check() -> None:
    records = _live_check_records(HEAD)
    records[0] = {**records[0], "conclusion": "failure"}
    run = FakeRun([(0, _lines(records))])
    with pytest.raises(landing.LandingError, match="live verification"):
        landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def test_verify_evidence_live_refuses_decision_mismatch() -> None:
    run = FakeRun([(0, _live_checks_payload(HEAD)), (0, _ruleset_contexts())])
    with pytest.raises(landing.LandingError, match="review decision"):
        landing.verify_evidence_live(run, "o/r", _live_pr(HEAD, "CHANGES_REQUESTED"), _evidence(HEAD))


def _live_threads(nodes: list[dict] | None = None, *, has_next: bool = False, cursor: str | None = None) -> dict:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": nodes or [],
                        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                    }
                }
            }
        }
    }


def test_verify_evidence_live_refuses_unclaimed_live_hold() -> None:
    run = FakeRun([(0, _live_checks_payload(HEAD)), (0, _ruleset_contexts())])
    with pytest.raises(landing.LandingError, match="durable hold"):
        landing.verify_evidence_live(
            run,
            "o/r",
            _live_pr(HEAD, labels=[{"name": "no-auto-merge"}]),
            _evidence(HEAD, hold_labels=[]),
        )


def test_verify_evidence_live_refuses_unresolved_review_thread() -> None:
    run = FakeRun(
        [
            (0, _live_checks_payload(HEAD)),
            (0, _ruleset_contexts()),
            (0, _live_threads([{"isResolved": False, "isOutdated": False}])),
        ]
    )
    with pytest.raises(landing.LandingError, match="unresolved"):
        landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def test_review_thread_verification_accepts_resolved_pages_and_counts_an_unresolved_outdated_thread() -> None:
    run = FakeRun(
        [
            (0, _live_threads([{"isResolved": True, "isOutdated": False}], has_next=True, cursor="next")),
            (0, _live_threads([{"isResolved": False, "isOutdated": True, "path": "a.py"}])),
        ]
    )
    unresolved = landing.unresolved_review_threads(run, "o/r", 3)
    assert [thread["path"] for thread in unresolved] == ["a.py"]
    assert "cursor=next" in run.calls[1]
    assert "a.py (outdated)" in landing.describe_unresolved_threads(unresolved)


def test_review_thread_verification_finds_nothing_when_every_thread_is_resolved() -> None:
    run = FakeRun([(0, _live_threads([{"isResolved": True, "isOutdated": True}]))])
    assert landing.unresolved_review_threads(run, "o/r", 3) == []


def test_consume_retry_allows_exactly_once_under_concurrency(tmp_path: Path) -> None:
    import threading

    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s", scope="pr", head=HEAD))
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(landing.consume_retry(tmp_path, "k", "rerun", HEAD)))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sum(1 for r in results if r["allowed"]) == 1


def test_rerecord_never_restores_spent_budget(tmp_path: Path) -> None:
    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s", scope="pr", head=HEAD))
    assert landing.consume_retry(tmp_path, "k", "rerun", HEAD)["allowed"] is True
    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s2", scope="pr", head=HEAD))
    assert landing.load_followup(tmp_path, "k").attempts == 1
    assert landing.consume_retry(tmp_path, "k", "rerun", HEAD)["allowed"] is False


def test_rerecording_a_new_head_starts_a_fresh_retry_budget(tmp_path: Path) -> None:
    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s", scope="pr", head=HEAD))
    assert landing.consume_retry(tmp_path, "k", "rerun", HEAD)["allowed"] is True

    landing.record_followup(tmp_path, "k", landing.FollowupState(owner="o", session="s2", scope="pr", head=OTHER))
    refreshed = landing.load_followup(tmp_path, "k")
    assert refreshed is not None
    assert refreshed.head == OTHER
    assert refreshed.attempts == 0
    assert refreshed.reentries == 0
    assert landing.consume_retry(tmp_path, "k", "rerun", OTHER)["allowed"] is True


def test_followup_new_head_clears_terminal_result_and_final_pr(tmp_path: Path) -> None:
    landing.record_followup(
        tmp_path,
        "k",
        _batch_followup(
            head=HEAD,
            terminal="merged",
            next_action="",
            final_pr={"number": 3, "node_id": "PR_3", "head": HEAD},
        ),
    )
    landing.record_followup(
        tmp_path,
        "k",
        _batch_followup(head=OTHER, session="s2", phase="review"),
    )

    refreshed = landing.load_followup(tmp_path, "k")
    assert refreshed is not None
    assert refreshed.head == OTHER
    assert refreshed.terminal is None
    assert refreshed.final_pr is None
    assert landing.resume_followup(refreshed)["status"] == "review"


def test_live_check_verdicts_reads_every_latest_suite_through_pagination() -> None:
    run = FakeRun([(0, _live_checks_payload(HEAD))])
    landing.live_check_verdicts(run, "o/r", HEAD)
    (cmd,) = run.calls
    assert cmd[:3] == ["gh", "api", "--paginate"]
    assert not any(part in ("-F", "--field", "--raw-field") for part in cmd)
    assert cmd[-1].startswith("repos/o/r/commits/") and "filter=latest" in cmd[-1]


def test_a_failed_live_check_read_refuses() -> None:
    with pytest.raises(landing.LandingError, match="live check verification failed"):
        landing.live_check_verdicts(FakeRun([(1, "boom")]), "o/r", HEAD)


def test_a_malformed_live_check_payload_refuses() -> None:
    with pytest.raises(landing.LandingError, match="unparseable live check payload"):
        landing.live_check_verdicts(FakeRun([(0, "not json")]), "o/r", HEAD)


def test_verify_evidence_live_prefers_latest_run_over_stale_success() -> None:
    records = _live_check_records(HEAD)
    records.append(
        {**records[0], "id": 1, "conclusion": "failure", "started_at": "2026-09-08T20:00:00Z"},
    )
    run = FakeRun([(0, _lines(records))])
    with pytest.raises(landing.LandingError, match="live verification"):
        landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def _stale_suite_records() -> list[dict]:
    records = _live_check_records(HEAD)
    stale = {
        **records[0],
        "id": 1,
        "conclusion": "failure",
        "started_at": "2026-09-08T18:00:00Z",
        "details_url": "https://github.com/o/r/actions/runs/77/job/1",
        "check_suite": {"id": 99},
    }
    return [*records, stale]


def test_verify_evidence_live_refuses_a_stale_failed_suite_hidden_by_a_newer_success() -> None:
    run = FakeRun([(0, _lines(_stale_suite_records()))])
    with pytest.raises(landing.LandingError, match=r"suite 99.*actions/runs/77"):
        landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def test_verify_evidence_live_accepts_a_cancelled_suite_superseded_by_a_newer_success() -> None:
    records = _stale_suite_records()
    records[-1] = {**records[-1], "conclusion": "cancelled"}
    run = FakeRun([(0, _lines(records)), (0, _ruleset_contexts()), (0, _live_threads())])
    landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def test_live_check_verdicts_report_the_newest_success_over_a_superseded_cancelled_suite() -> None:
    records = _stale_suite_records()
    records[-1] = {**records[-1], "conclusion": "cancelled"}
    run = FakeRun([(0, _lines(records))])
    verdicts = landing.live_check_verdicts(run, "o/r", HEAD)
    assert {item["conclusion"] for item in verdicts.values()} == {"success"}


def test_verify_evidence_live_refuses_a_hidden_failure_on_a_ruleset_check_outside_the_evidence() -> None:
    records = _live_check_records(HEAD)
    template = records[0]
    records += [
        {**template, "id": 5, "name": "review", "check_suite": {"id": 51}, "started_at": "2026-09-08T20:00:00Z"},
        {
            **template,
            "id": 6,
            "name": "review",
            "conclusion": "failure",
            "check_suite": {"id": 52},
            "started_at": "2026-09-08T19:00:00Z",
            "details_url": "https://github.com/o/r/actions/runs/88/job/6",
        },
    ]
    run = FakeRun([(0, _lines(records)), (0, _ruleset_contexts())])
    with pytest.raises(landing.LandingError, match=r"review.*actions/runs/88.*make pr-rerun"):
        landing.verify_evidence_live(run, "o/r", _live_pr(HEAD), _evidence(HEAD))


def test_hidden_failed_suites_reports_the_run_to_rerun() -> None:
    run = FakeRun([(0, _lines(_stale_suite_records())), (0, "\n".join(landing.REQUIRED_CONTEXTS))])
    (reason,) = landing.hidden_failed_suites(run, "o/r", "develop", HEAD)
    assert "actions/runs/77" in reason and "make pr-rerun" in reason
    assert "rules/branches/develop" in run.calls[1][-1]


def test_hidden_failed_suites_is_empty_when_every_suite_is_green() -> None:
    run = FakeRun([(0, _live_checks_payload(HEAD)), (0, "\n".join(landing.REQUIRED_CONTEXTS))])
    assert landing.hidden_failed_suites(run, "o/r", "develop", HEAD) == []


def test_hidden_failed_suites_refuses_when_the_branch_lists_no_required_checks() -> None:
    with pytest.raises(landing.LandingError, match="no required status checks"):
        landing.hidden_failed_suites(FakeRun([(0, _live_checks_payload(HEAD)), (0, "")]), "o/r", "develop", HEAD)


def test_bound_withdraw_requires_declared_node_and_head() -> None:
    pr = {
        "number": 3,
        "id": "PR_node_3",
        "headRefName": "feat/x",
        "headRefOid": HEAD,
        "state": "OPEN",
        "autoMergeRequest": {"id": "queue"},
        "labels": [],
    }
    run = FakeRun([(0, [pr])])
    with pytest.raises(landing.WrongPR, match="node id"):
        landing.bound_withdraw(run, "o/r", "feat/x", 3, expected_node_id="PR_other", expected_head=HEAD)
    assert len(run.calls) == 1
    assert all("disable-auto" not in " ".join(call) for call in run.calls)


def test_resolve_pr_rejects_stale_declared_head() -> None:
    run = FakeRun([(0, [{"number": 3, "id": "PR_node_3", "headRefName": "feat/x", "headRefOid": OTHER}])])
    with pytest.raises(landing.WrongPR, match="head"):
        landing.resolve_pr(run, "o/r", "feat/x", expected_number=3, expected_node_id="PR_node_3", expected_head=HEAD)


def test_enqueue_bound_path_rechecks_full_pr_identity() -> None:
    run = FakeRun(
        [
            (
                0,
                {
                    "number": 3,
                    "id": "PR_node_3",
                    "headRefName": "feat/x",
                    "headRefOid": HEAD,
                    "state": "OPEN",
                    "reviewDecision": "APPROVED",
                },
            ),
            (0, _live_threads()),
            (0, ""),
            (0, "x.py\n"),
            (0, ""),
        ]
    )
    assert landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD, expected_branch="feat/x", expected_node_id="PR_node_3")[
        "enqueued"
    ]
    assert "--match-head-commit" in run.calls[-1]


@pytest.mark.parametrize("decision", ["", "APPROVED"])
def test_enqueue_preserves_the_verified_review_decision(decision: str) -> None:
    pr = {
        "number": 3,
        "id": "PR_node_3",
        "headRefName": "feat/x",
        "headRefOid": HEAD,
        "state": "OPEN",
        "reviewDecision": decision,
    }
    run = FakeRun([(0, pr), (0, _live_threads()), (0, ""), (0, "x.py\n"), (0, "")])
    result = landing.enqueue_pr(
        run,
        "o/r",
        3,
        HEAD,
        HEAD,
        expected_branch="feat/x",
        expected_node_id="PR_node_3",
        expected_review_decision=decision,
    )
    assert result["enqueued"] is True
    assert "--match-head-commit" in run.calls[-1]


@pytest.mark.parametrize("before,after", [("", "CHANGES_REQUESTED"), ("APPROVED", ""), ("", "APPROVED")])
def test_enqueue_refuses_a_changed_review_decision(before: str, after: str) -> None:
    pr = {
        "number": 3,
        "id": "PR_node_3",
        "headRefName": "feat/x",
        "headRefOid": HEAD,
        "state": "OPEN",
        "reviewDecision": after,
    }
    run = FakeRun([(0, pr)])
    with pytest.raises(landing.LandingError, match="review disposition changed"):
        landing.enqueue_pr(
            run,
            "o/r",
            3,
            HEAD,
            HEAD,
            expected_branch="feat/x",
            expected_node_id="PR_node_3",
            expected_review_decision=before,
        )
    assert len(run.calls) == 1


def test_enqueue_does_not_accept_a_blocking_review_as_the_expected_decision() -> None:
    run = FakeRun([])
    with pytest.raises(landing.LandingError, match="review decision"):
        landing.enqueue_pr(
            run,
            "o/r",
            3,
            HEAD,
            HEAD,
            expected_branch="feat/x",
            expected_node_id="PR_node_3",
            expected_review_decision="CHANGES_REQUESTED",
        )
    assert run.calls == []


@pytest.mark.parametrize("decision", ["", "APPROVED"])
def test_ready_forwards_the_live_verified_review_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    repo = _repo(tmp_path / "r")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    identity = _identity(repo, head)
    pr = {"number": 3, "id": "PR_node_3", "headRefOid": head}
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(
        json.dumps(
            {
                "delivery_mode": "serial",
                "review_decision": decision,
                "dispositions_complete": True,
                "check_runs": _green_checks(head),
            }
        )
    )
    monkeypatch.setattr(landing, "require_start_identity", lambda *a, **kw: {})
    monkeypatch.setattr(landing, "resolve_pr", lambda *a, **kw: pr)
    monkeypatch.setattr(landing, "view_pr", lambda *a, **kw: pr)
    monkeypatch.setattr(landing, "live_commit_statuses", lambda *a, **kw: {})
    events: list[str] = []

    def verify(*args: object) -> None:
        assert args[-1].review_decision == decision
        events.append("verified")

    def enqueue(*args: object, **kwargs: object) -> dict:
        assert events == ["verified"]
        assert kwargs["expected_review_decision"] == decision
        events.append("enqueued")
        return {"enqueued": True}

    monkeypatch.setattr(landing, "verify_evidence_live", verify)
    monkeypatch.setattr(landing, "enqueue_pr", enqueue)
    args = argparse.Namespace(
        expected_head=head,
        pr=3,
        pr_node_id=None,
        repo="o/r",
        evidence_json=evidence_path,
        require_batch=False,
        worktree_id=None,
        arm=True,
    )
    assert landing._run_ready(args, identity, identity.branch, repo) == 0
    assert events == ["verified", "enqueued"]


def test_enqueue_bound_path_rejects_new_unresolved_thread() -> None:
    run = FakeRun(
        [
            (
                0,
                {
                    "number": 3,
                    "id": "PR_node_3",
                    "headRefName": "feat/x",
                    "headRefOid": HEAD,
                    "state": "OPEN",
                    "reviewDecision": "APPROVED",
                },
            ),
            (0, _live_threads([{"isResolved": False, "isOutdated": False}])),
        ]
    )
    with pytest.raises(landing.LandingError, match="unresolved"):
        landing.enqueue_pr(run, "o/r", 3, HEAD, HEAD, expected_branch="feat/x", expected_node_id="PR_node_3")


def test_worktree_binding_rejects_a_reused_checkout_identity(tmp_path: Path) -> None:
    identity = landing.GitIdentity(
        repo=str(tmp_path / "repo"),
        repository="o/r",
        branch="feat/x",
        worktree=str(tmp_path / "repo"),
        head=HEAD,
        base=HEAD,
        upstream="origin/feat/x",
        lifecycle_id="worktree-generation-1",
    )
    with pytest.raises(landing.LandingError, match="worktree lifecycle"):
        landing.check_worktree_binding(identity, worktree_id="worktree-generation-2")


def test_github_repository_normalizes_supported_origin_forms() -> None:
    for origin in (
        "https://github.com/BenchBox-dev/BenchBox.git",
        "git@github.com:BenchBox-dev/BenchBox.git",
        "ssh://git@github.com/BenchBox-dev/BenchBox.git",
    ):
        assert landing.github_repository(origin) == "benchbox-dev/benchbox"
    with pytest.raises(landing.LandingError):
        landing.github_repository("https://BenchBox-dev.github.com/BenchBox.git")
    with pytest.raises(landing.LandingError, match="owner/name"):
        landing.normalize_github_repository("/tmp/checkout")


def test_git_identity_and_cli_bind_repo_to_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "r")
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@github.com:BenchBox-dev/BenchBox.git"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    identity = landing.git_identity(repo)
    assert identity.repository == "benchbox-dev/benchbox"
    monkeypatch.setattr(landing, "live_run", lambda _: pytest.fail("foreign repository reached gh"))
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}", encoding="utf-8")
    for command in (
        ["start"],
        ["withdraw", "--pr", "3"],
        ["ready", "--pr", "3", "--expected-head", "a" * 40, "--evidence-json", str(evidence)],
    ):
        assert landing.main(["--repo", "foreign/repository", "--worktree", str(repo), *command]) == 1


requires_posix_make = pytest.mark.skipif(
    os.name == "nt" or shutil.which("make") is None,
    reason="needs GNU Make and a POSIX shell; the stubs are shell scripts",
)


def _dry_run(tmp_path: Path, *arguments: str) -> list[str]:
    stubs = tmp_path / "dry-run-bin"
    stubs.mkdir()
    (stubs / "gh").write_text('#!/bin/sh\necho "dry run must not call gh: $*" >&2\nexit 99\n', encoding="utf-8")
    (stubs / "gh").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(["make", "-n", *arguments], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    return shlex.split(result.stdout.replace("\\\n", " "))


def _adjacent(tokens: list[str]) -> set[tuple[str, str]]:
    return set(zip(tokens, tokens[1:], strict=False))


@requires_posix_make
@pytest.mark.parametrize("target", ["pr-landing-start", "pr-landing-withdraw", "pr-landing-ready"])
def test_landing_targets_pass_the_repository_worktree_and_branch(target: str, tmp_path: Path) -> None:
    tokens = _dry_run(tmp_path, target, "REPO=o/r", "BRANCH=feat/x", "PR=3", "HEAD=abc", "EVIDENCE=e.json")

    assert "scripts/pr_landing.py" in tokens
    assert {("--repo", "o/r"), ("--worktree", "."), ("--branch", "feat/x")} <= _adjacent(tokens)


def _recorded_make(tmp_path: Path, *arguments: str) -> list[list[str]]:
    stubs = tmp_path / "recorded-make-bin"
    stubs.mkdir()
    calls = tmp_path / "make-calls.txt"
    (stubs / "fake-make").write_text(
        f'#!/bin/sh\nfor word in "$@"; do printf \'%s\\n\' "$word" >> "{calls}"; done\necho --- >> "{calls}"\n',
        encoding="utf-8",
    )
    (stubs / "fake-make").chmod(0o755)
    (stubs / "gh").write_text('#!/bin/sh\necho "must not call gh: $*" >&2\nexit 99\n', encoding="utf-8")
    (stubs / "gh").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run(
        ["make", f"MAKE={stubs / 'fake-make'}", *arguments],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    blocks = calls.read_text(encoding="utf-8").split("---\n")
    return [block.splitlines() for block in blocks if block.strip()]


@requires_posix_make
def test_pr_ready_with_evidence_runs_the_readiness_transaction_and_arms_the_exact_head(tmp_path: Path) -> None:
    (call,) = _recorded_make(tmp_path, "pr-ready", "REPO=o/r", "BRANCH=feat/x", "PR=3", "HEAD=abc", "EVIDENCE=e.json")
    assert "pr-arm-auto-merge" in call
    assert {"PR=3", "HEAD=abc", "EVIDENCE=e.json"} <= {word.strip('"') for word in call}

    tokens = _dry_run(
        tmp_path, "pr-landing-ready", "REPO=o/r", "BRANCH=feat/x", "PR=3", "HEAD=abc", "EVIDENCE=e.json", "ARM=1"
    )
    assert {("--expected-head", "abc"), ("--evidence-json", "e.json")} <= _adjacent(tokens)
    assert "--arm" in tokens


@requires_posix_make
def test_pr_arm_auto_merge_forwards_the_evidence_and_exact_head_to_the_readiness_transaction(tmp_path: Path) -> None:
    (call,) = _recorded_make(tmp_path, "pr-arm-auto-merge", "REPO=o/r", "PR=3", "HEAD=abc", "EVIDENCE=e.json")

    assert "pr-landing-ready" in call
    assert {"PR=3", "HEAD=abc", "EVIDENCE=e.json", "ARM=1"} <= set(call)


@requires_posix_make
def test_pr_ready_without_evidence_arms_through_pr_arm_and_never_calls_gh_merge(tmp_path: Path) -> None:
    (call,) = _recorded_make(tmp_path, "pr-ready", "REPO=o/r", "PR=3", "HEAD=abc")

    assert "pr-arm" in call and "PR=3" in call and "HEAD=abc" in call
    assert not {"merge", "--auto"} <= set(call)


@requires_posix_make
def test_pr_arm_auto_merge_refuses_to_arm_without_readiness_evidence() -> None:
    result = subprocess.run(
        ["make", "pr-arm-auto-merge", "PR=3", "HEAD=abc", "REPO=o/r"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "EVIDENCE" in result.stderr


_RECORDER = """#!{python}
import json, os, sys
with open(os.environ["CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps([os.path.basename(sys.argv[0]), sys.argv[1:]]) + "\\n")
if "scripts/pr_base.py" in sys.argv:
    print(os.environ.get("PR_OPEN_BASE") or "develop")
    sys.exit(0)
if "scripts/changelog_fragments.py" in sys.argv and os.environ.get("REAL_ROOT"):
    import subprocess
    rest = sys.argv[sys.argv.index("scripts/changelog_fragments.py") + 1:]
    sys.exit(subprocess.call([sys.executable, os.environ["REAL_ROOT"] + "/scripts/changelog_fragments.py", *rest]))
if "--check-create-only" in sys.argv:
    sys.exit(int(os.environ.get("OPEN_PR_EXIT", "0")))
if "--verify-parent" in sys.argv:
    sys.exit(int(os.environ.get("VERIFY_EXIT", "0")))
if "cloud-gateway" in sys.argv:
    sys.exit(int(os.environ.get("GATEWAY_EXIT", "0")))
if "scripts/local_review.py" in sys.argv:
    if os.environ.get("LOCAL_REVIEW_CAUSE"):
        with open(sys.argv[sys.argv.index("--unavailable-out") + 1], "w", encoding="utf-8") as handle:
            handle.write("availability: " + os.environ["LOCAL_REVIEW_CAUSE"] + "\\n")
    sys.exit(int(os.environ["LOCAL_REVIEW_EXIT"]))
if "scripts/pr_open_rest.py" in sys.argv:
    print(os.environ["PUBLISH"], 7, "https://github.com/BenchBox-dev/BenchBox/pull/7")
"""
_GIT = """#!/bin/sh
[ -z "$GIT_LOG" ] || echo "$*" >> "$GIT_LOG"
if [ "$1" = -C ]; then shift 2; fi
case "$1 $2" in
  "branch --show-current") echo feat/x ;;
  "remote get-url") echo git@github.com:BenchBox-dev/BenchBox.git ;;
  "--no-replace-objects show") cat "$REAL_ROOT/pyproject.toml" ;;
  "rev-parse origin/develop") [ -z "$BASE_SHA" ] || echo "$BASE_SHA" ;;
  "log --no-merges") [ -z "$REVERTS_SHA" ] || echo "This reverts commit $REVERTS_SHA." ;;
  "merge-base --is-ancestor") ;;
  "cat-file -e") exit "${CAT_FILE_EXIT:-0}" ;;
  "patch-id --verbatim") cat | cksum | cut -d' ' -f1 | sed 's/$/ -/' ;;
  "diff --binary")
    if [ "$4" = "$BASE_SHA" ]; then printf '%s\\n' "$NET_DIFF"; else printf '%s\\n' "$REVERSE_DIFF"; fi ;;
  "diff --name-only")
    case "$*" in
      *\\^*--diff-filter=A*|*--diff-filter=A*\\^*) [ -z "$REVERTED_ADDED" ] || printf '%s\\n' "$REVERTED_ADDED" ;;
      *\\^*) [ -z "$REVERTED_PATHS" ] || printf '%s\\n' "$REVERTED_PATHS" ;;
      *--diff-filter=A" "*) [ -z "$ADDED_FILES" ] || printf '%s\\n' "$ADDED_FILES" ;;
      *) [ -z "$CHANGED_FILES" ] || printf '%s\\n' "$CHANGED_FILES" ;;
    esac ;;
  "rev-parse HEAD")
    if [ -n "$HEAD_MOVES" ] && [ -f "$GIT_LOG.seen" ]; then echo 2222222222222222222222222222222222222222
    else : > "$GIT_LOG.seen"; echo 1111111111111111111111111111111111111111; fi ;;
esac
exit 0
"""


def _run_pr_open_result(
    tmp_path: Path, publish: str, local_review_exit: int, *variables: str, head_moves: bool = False
) -> tuple[subprocess.CompletedProcess[bytes], list[list[object]], list[str]]:
    stubs = tmp_path / "bin"
    work = tmp_path / "work"
    stubs.mkdir(parents=True)
    work.mkdir(parents=True)
    for name, body in (
        ("git", _GIT),
        ("uv", _RECORDER.format(python=sys.executable)),
        ("python3", _RECORDER.format(python=sys.executable)),
        ("fake-make", _RECORDER.format(python=sys.executable)),
    ):
        (stubs / name).write_text(body, encoding="utf-8")
        (stubs / name).chmod(0o755)
    makefile = make_targets.makefile_sources(ROOT)
    start = makefile.index(".PHONY: pr-open\n")
    (work / "Makefile").write_text(makefile[start : makefile.index("\n\n", start)] + "\n", encoding="utf-8")
    calls = tmp_path / "calls.jsonl"
    git_log = tmp_path / "git.log"
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(calls),
        "GIT_LOG": str(git_log),
        "PUBLISH": publish,
        "BENCHBOX_CODEX_VPN": "0",
        "LOCAL_REVIEW_EXIT": str(local_review_exit),
        "HEAD_MOVES": "1" if head_moves else "",
        "VERIFY_EXIT": os.environ.get("VERIFY_EXIT", "0"),
        "LOCAL_REVIEW_CAUSE": os.environ.get("LOCAL_REVIEW_CAUSE", ""),
    }
    result = subprocess.run(
        ["make", "-s", "pr-open", f"MAKE={stubs / 'fake-make'}", *variables],
        cwd=work,
        env=env,
        check=False,
        capture_output=True,
    )
    recorded = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
    pushes = (
        [line for line in git_log.read_text(encoding="utf-8").splitlines() if line.startswith("push")]
        if git_log.exists()
        else []
    )
    return result, recorded, pushes


def _run_pr_open(tmp_path: Path, publish: str, *variables: str) -> list[list[object]]:
    result, recorded, _ = _run_pr_open_result(tmp_path, publish, 0, *variables)
    result.check_returncode()
    return recorded


def _makes(calls: list[list[object]]) -> list[list[str]]:
    return [list(map(str, args)) for name, args in calls if name == "fake-make"]


@requires_posix_make
def test_pr_open_hands_the_title_and_head_to_the_publisher_and_does_not_arm_by_default(tmp_path: Path) -> None:
    title = """fix: it's "quoted" $HOME $(touch sentinel) `touch sentinel2`"""
    calls = _run_pr_open(tmp_path, "created", f"TITLE={title}")

    (publisher,) = [args for name, args in calls if name == "uv" and "scripts/pr_open_rest.py" in args]
    assert {("--title", title), ("--head-spec", "feat/x"), ("--branch", "feat/x")} <= _adjacent(publisher)
    assert not [m for m in _makes(calls) if "pr-arm" in m or "pr-ready" in m]
    assert not (tmp_path / "work" / "sentinel").exists() and not (tmp_path / "work" / "sentinel2").exists()


@requires_posix_make
@pytest.mark.parametrize("publish", ["created", "reused"])
def test_pr_open_ready_arms_the_pushed_head_through_pr_arm(tmp_path: Path, publish: str) -> None:
    makes = _makes(_run_pr_open(tmp_path, publish, "READY=1"))

    (arm,) = [m for m in makes if "pr-arm" in m]
    assert {"PR=7", "HEAD=1111111111111111111111111111111111111111"} <= set(arm)
    assert not [m for m in makes if "pr-ready" in m]


@requires_posix_make
def test_pr_open_with_evidence_arms_only_a_reused_pr(tmp_path: Path) -> None:
    reused = _makes(_run_pr_open(tmp_path / "reused", "reused", "READY=1", "EVIDENCE=e.json"))
    (ready,) = [m for m in reused if "pr-ready" in m]
    assert {"EVIDENCE=e.json", "URL=https://github.com/BenchBox-dev/BenchBox/pull/7"} <= set(ready)
    assert not [m for m in reused if "pr-arm" in m]

    created = _makes(_run_pr_open(tmp_path / "created", "created", "READY=1", "EVIDENCE=e.json"))
    assert not [m for m in created if "pr-arm" in m or "pr-ready" in m]


_DRY_RUN_TARGETS = [
    ("pr-open", ["TITLE=fix: x y"]),
    ("pr-preflight", []),
    ("pr-refresh", []),
    ("pr-fanout", []),
    ("skill-sync", []),
    ("pr-preflight-fast-tests", []),
    ("pr-content-guard", ["PATH_LISTS=/nonexistent"]),
    ("pr-ready", ["PR=3", "HEAD=abc", "EVIDENCE=e.json"]),
    ("pr-ready", ["URL=https://github.com/o/r/pull/3", "HEAD=abc"]),
    ("pr-arm-auto-merge", ["PR=3", "HEAD=abc", "EVIDENCE=e.json"]),
]


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return done.stdout.strip()


def _landing_repo(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "develop", str(remote))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "develop")
    shutil.copy(ROOT / "Makefile", repo / "Makefile")
    shutil.copytree(ROOT / "make", repo / "make")
    (repo / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "make_timing_shell.sh", repo / "scripts" / "make_timing_shell.sh")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "origin", "develop")
    _git(repo, "checkout", "-q", "-b", "feat/x")
    (repo / "feature.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-q", "-m", "feat: x")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "ahead.txt").write_text("y\n", encoding="utf-8")
    _git(other, "add", "ahead.txt")
    _git(other, "commit", "-q", "-m", "develop moves")
    _git(other, "push", "-q", "origin", "develop")
    return repo, remote


def _snapshot(*roots: Path) -> list[tuple[str, int]]:
    return sorted((str(path), path.stat().st_size) for root in roots for path in root.rglob("*") if path.is_file())


@requires_posix_make
@pytest.mark.parametrize(("target", "variables"), _DRY_RUN_TARGETS)
def test_dry_run_of_a_landing_target_touches_nothing_and_exits_zero(
    tmp_path: Path, target: str, variables: list[str]
) -> None:
    repo, remote = _landing_repo(tmp_path)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "external-calls.log"
    for name in ("gh", "uv", "python3"):
        (stubs / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\nexit 99\n', encoding="utf-8")
        (stubs / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "BENCHBOX_MAKE_TIMINGS"}
    env["PATH"] = f"{stubs}{os.pathsep}{os.environ['PATH']}"
    head = _git(repo, "rev-parse", "HEAD")
    remote_refs = _git(remote, "for-each-ref")
    files = _snapshot(repo, remote)

    result = subprocess.run(
        ["make", "-n", target, *variables], cwd=repo, env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert "dry-run" in result.stdout and f"skipping {target}" in result.stdout
    assert not calls.exists()
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(remote, "for-each-ref") == remote_refs
    assert _snapshot(repo, remote) == files


@requires_posix_make
@pytest.mark.parametrize(
    ("flags", "statuses"),
    [
        (["-n"], (0,)),
        (["--dry-run"], (0,)),
        (["--just-print"], (0,)),
        (["--recon"], (0,)),
        (["-sn"], (0,)),
        (["-kn"], (0,)),
        (["-t"], (0,)),
        (["-n", "-j2"], (0,)),
        (["-n", "--no-print-directory"], (0,)),
        (["--no-print-directory", "-n"], (0,)),
        (["-k", "--warn-undefined-variables", "-n"], (0,)),
        (["-I", "/tmp", "-n"], (0,)),
        (["-t", "--no-print-directory"], (0,)),
        (["--no-print-directory", "-q"], (0, 1)),
        (["-q"], (0, 1)),
        (["-sq"], (0, 1)),
    ],
)
def test_every_dry_run_spelling_stops_pr_open(tmp_path: Path, flags: list[str], statuses: tuple[int, ...]) -> None:
    repo, remote = _landing_repo(tmp_path)
    remote_refs = _git(remote, "for-each-ref")

    result = subprocess.run(
        ["make", *flags, "pr-open", "TITLE=fix: x y"],
        cwd=repo,
        env={k: v for k, v in os.environ.items() if k != "BENCHBOX_MAKE_TIMINGS"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode in statuses, result.stderr
    assert "dry-run (-n, -q or -t): skipping pr-open" in result.stdout
    assert _git(remote, "for-each-ref") == remote_refs


@requires_posix_make
@pytest.mark.parametrize(
    "title",
    [
        "fix: x y",
        "fix: handle n",
        "fix: add -n and -q flags",
        "fix: n q t -t --dry-run",
        "fix(core): parens (and) more",
        "fix: $(touch pwned) `touch pwned2` ; touch pwned3",
        'fix: it\'s "quoted"',
    ],
)
def test_a_real_run_reaches_the_pr_open_recipe_whatever_the_title_says(tmp_path: Path, title: str) -> None:
    repo, _ = _landing_repo(tmp_path)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "uv").write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    (stubs / "uv").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "BENCHBOX_MAKE_TIMINGS": "0"}

    result = subprocess.run(
        ["make", "pr-open", f"TITLE={title}", "MAKE=true"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert "dry-run" not in result.stdout
    assert "BASE must be develop or a release/X.Y.x maintenance line" in result.stderr
    assert not list(repo.glob("pwned*"))


def test_makefile_has_separate_bounded_all_open_status_view() -> None:
    makefile = make_targets.makefile_sources(ROOT)
    assert "PR_STATUS_ALL_OPEN_LIMIT ?= 1000" in makefile
    status = makefile.split("pr-status:", 1)[1].split("\n\n", 1)[0]
    assert "PR_STATUS_LIMIT" in status
    assert "ALL_OPEN" in status
    assert "PR_STATUS_ALL_OPEN_LIMIT" in status
    assert "All open develop PRs" in status


@requires_posix_make
def test_pr_open_runs_the_local_oracle_review_before_any_push(tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text("body\n", encoding="utf-8")
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, f"PR_BODY_FILE={body}")

    assert result.returncode == 0
    review_index = next(
        index for index, (name, args) in enumerate(calls) if name == "python3" and "scripts/local_review.py" in args
    )
    publish_index = next(index for index, (_, args) in enumerate(calls) if "scripts/pr_open_rest.py" in args)
    assert review_index < publish_index
    review = calls[review_index][1]
    assert {
        ("--policy", ".github/review.yml"),
        ("--base-ref", "origin/develop"),
    } <= set(zip(review, review[1:], strict=False))
    assert ("--head", "1111111111111111111111111111111111111111") in set(zip(review, review[1:], strict=False))
    assert len(pushes) == 1


@requires_posix_make
@pytest.mark.parametrize("gateway_exit", [0, 1])
def test_pr_open_requires_a_fresh_codex_gateway_before_review(tmp_path: Path, gateway_exit: int) -> None:
    result, calls, pushes = _run_pr_open_result(
        tmp_path, "created", 0, "BENCHBOX_CODEX_VPN=1", f"GATEWAY_EXIT={gateway_exit}"
    )
    gateway = next(i for i, (_, args) in enumerate(calls) if "cloud-gateway" in args)
    assert "ACTION=up" in calls[gateway][1]
    reviews = [i for i, (_, args) in enumerate(calls) if "scripts/local_review.py" in args]
    if gateway_exit:
        assert result.returncode != 0
        assert not reviews
        assert not pushes
    else:
        assert result.returncode == 0, result.stderr
        assert reviews == [gateway + 1]
        assert len(pushes) == 1


@requires_posix_make
def test_pr_open_with_a_parent_reviews_against_it_and_opens_a_draft_on_it(tmp_path: Path) -> None:
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, "PARENT=feat/parent")

    assert result.returncode == 0
    names = [(name, args) for name, args in calls if name in ("uv", "python3")]
    verify = next(i for i, (_, args) in enumerate(names) if "--verify-parent" in args)
    review = next(i for i, (_, args) in enumerate(names) if "scripts/local_review.py" in args)
    publish = next(
        i for i, (_, args) in enumerate(names) if "scripts/pr_open_rest.py" in args and "--verify-parent" not in args
    )
    assert verify < review < publish
    assert {("--parent", "feat/parent"), ("--branch", "feat/x")} <= _adjacent(names[verify][1])
    assert {("--base-ref", "origin/feat/parent"), ("--trusted-ref", "origin/develop")} <= _adjacent(names[review][1])
    assert {("--parent", "feat/parent")} <= _adjacent(names[publish][1])
    assert "--draft" in names[publish][1]
    assert len(pushes) == 1


@requires_posix_make
def test_pr_open_with_a_refused_parent_stops_before_the_review_and_any_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERIFY_EXIT", "1")
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, "PARENT=feat/parent")

    assert result.returncode != 0
    assert not [args for name, args in calls if name == "python3" and "scripts/local_review.py" in args]
    assert not [args for _, args in calls if "scripts/pr_open_rest.py" in args and "--verify-parent" not in args]
    assert pushes == []


@requires_posix_make
@pytest.mark.parametrize("exit_code", [1, 2])
def test_pr_open_refuses_before_any_push_when_the_local_oracle_review_does_not_clear(
    tmp_path: Path, exit_code: int
) -> None:
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", exit_code)

    assert result.returncode != 0
    assert "local review did not clear this head" in result.stderr.decode()
    assert pushes == []
    assert not [args for _, args in calls if "scripts/pr_open_rest.py" in args]


@requires_posix_make
def test_pr_open_opens_a_draft_with_the_cause_when_the_local_review_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCAL_REVIEW_CAUSE", "gateway unreachable")
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 2, "READY=1")

    assert result.returncode == 0, result.stderr.decode()
    (publisher,) = [args for name, args in calls if name == "uv" and "scripts/pr_open_rest.py" in args]
    assert ("--local-review-unavailable", "gateway unreachable") in _adjacent(publisher)
    assert "--draft" in publisher
    assert len(pushes) == 1
    assert not [m for m in _makes(calls) if "pr-arm" in m or "pr-ready" in m]
    assert "hosted review-verdict decides" in result.stdout.decode()


@requires_posix_make
@pytest.mark.parametrize(("exit_code", "cause"), [(2, ""), (1, "gateway unreachable"), (3, "gateway unreachable")])
def test_pr_open_still_refuses_unless_the_unavailable_exit_names_an_availability_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, cause: str
) -> None:
    monkeypatch.setenv("LOCAL_REVIEW_CAUSE", cause)
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", exit_code)

    assert result.returncode != 0
    assert "local review did not clear this head" in result.stderr.decode()
    assert pushes == []
    assert not [args for _, args in calls if "scripts/pr_open_rest.py" in args]


@requires_posix_make
@pytest.mark.parametrize(
    ("variables", "create_only"), [((), False), (("CREATE_ONLY=0",), False), (("CREATE_ONLY=1",), True)]
)
def test_pr_open_passes_create_only_to_the_publisher_only_when_set(
    tmp_path: Path, variables: tuple[str, ...], create_only: bool
) -> None:
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, *variables)

    result.check_returncode()
    publishers = [args for _, args in calls if "scripts/pr_open_rest.py" in args]
    assert ["--check-create-only" in args for args in publishers] == ([True, False] if create_only else [False])
    assert ("--create-only" in publishers[-1]) is create_only
    assert pushes


@requires_posix_make
@pytest.mark.parametrize("value", ["true", "yes", "1 "])
def test_pr_open_refuses_an_unknown_create_only_value_before_any_push(tmp_path: Path, value: str) -> None:
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, f"CREATE_ONLY={value}")

    assert result.returncode == 2
    assert "CREATE_ONLY must be 0 or 1" in result.stderr.decode()
    assert pushes == []
    assert not [args for _, args in calls if "scripts/pr_open_rest.py" in args]


@requires_posix_make
def test_pr_open_with_create_only_refuses_an_open_pr_before_any_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPEN_PR_EXIT", "1")
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, "CREATE_ONLY=1")

    assert result.returncode != 0
    assert "Nothing was pushed" in result.stderr.decode()
    assert pushes == []
    (publisher,) = [args for _, args in calls if "scripts/pr_open_rest.py" in args]
    assert "--check-create-only" in publisher


@requires_posix_make
def test_pr_open_pushes_and_arms_the_reviewed_sha_when_the_branch_ref_moves_during_the_review(tmp_path: Path) -> None:
    reviewed = "1111111111111111111111111111111111111111"
    result, calls, pushes = _run_pr_open_result(tmp_path, "created", 0, "READY=1", head_moves=True)

    assert result.returncode == 0
    assert pushes == [f"push origin {reviewed}:refs/heads/feat/x"]
    review = next(args for name, args in calls if name == "python3" and "scripts/local_review.py" in args)
    assert ("--head", reviewed) in set(zip(review, review[1:], strict=False))
    (arm,) = [m for m in _makes(calls) if "pr-arm" in m]
    assert f"HEAD={reviewed}" in arm


def test_pr_open_never_selects_the_reviewer_copy() -> None:
    makefile = make_targets.makefile_sources(ROOT)
    start = makefile.index(".PHONY: pr-open\n")
    recipe = makefile[start : makefile.index("\n\n", start)]
    assert "scripts/local_review.py" in recipe
    assert "--reviewer-ref" not in recipe


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (f"review: waiting for the review's verdict on {'a' * 40}, or a stand-in attestation", "pending"),
        (f"review: waiting for the review's verdict on {'b' * 40}, or a stand-in attestation", "failure"),
        (f"review: waiting for the review's verdict on {'a' * 40}, or a stand-in attestation", "pending"),
        (f"review: waiting for the review's verdict on {'b' * 40}, or a stand-in attestation", "failure"),
        (f"Waiting for review-verdict · comment `Stand-in review: APPROVE {'a' * 40}` to waive", "pending"),
        (f"Waiting for review-verdict · comment `Stand-in review: APPROVE {'b' * 40}` to waive", "failure"),
        ("Waiting for review-verdict · comment `Stand-in review: APPROVE` to waive", "failure"),
        (f"Stand-in review: APPROVE {'a' * 40} while waiting for review-verdict", "failure"),
        (f"Awaiting review-verdict · Stand-in review: APPROVE {'a' * 40}", "failure"),
        ("review: the oracle's latest review reports SHIP WITH FIXES, not success", "failure"),
        ("review: error: could not fetch reviews", "failure"),
        ("", "failure"),
    ],
)
def test_live_statuses_distinguish_waiting_from_failed_oracle(description: str, expected: str) -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        assert "--paginate" in cmd
        assert cmd[-1] == f"repos/o/r/commits/{'a' * 40}/statuses?per_page=100"
        return 0, f"review-gate\tfailure\tbenchbox-review[bot]\tBot\t{description}\n"

    assert landing.live_commit_statuses(run, "o/r", "a" * 40) == {"review-gate": expected}


@pytest.mark.parametrize(("login", "account_type"), [("joeharris76", "User"), ("benchbox-review", "User"), ("", "")])
def test_live_statuses_ignore_an_review_gate_status_the_app_did_not_create(login: str, account_type: str) -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        return 0, (
            f"review-gate\tsuccess\t{login}\t{account_type}\tforged\n"
            "review-gate\tfailure\tbenchbox-review[bot]\tBot\treview: waiting\n"
        )

    assert landing.live_commit_statuses(run, "o/r", "a" * 40) == {"review-gate": "failure"}


def test_live_statuses_without_an_app_review_gate_status_omit_the_context() -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        return 0, "review-gate\tsuccess\tjoeharris76\tUser\tforged\n"

    assert landing.live_commit_statuses(run, "o/r", "a" * 40) == {}


def test_live_statuses_keep_newest_context_across_paginated_results() -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        assert "--paginate" in cmd
        return 0, "core\tsuccess\n" + "optional\tsuccess\n" * 100 + "hold\tfailure\ncore\tfailure\nhold\tsuccess\n"

    assert landing.live_commit_statuses(run, "o/r", "a" * 40) == {
        "core": "success",
        "optional": "success",
        "hold": "failure",
    }


def test_live_statuses_keep_contexts_that_contain_spaces() -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        return 0, "build / test\tfailure\tboom\nlint\tsuccess\n"

    assert landing.live_commit_statuses(run, "o/r", "a" * 40) == {"build / test": "failure", "lint": "success"}


def _batch(tmp_path: Path, scope: dict[str, list[str]] | None = None) -> fx.BatchFixture:
    repo = _repo(tmp_path / "r")
    batch = fx.BatchFixture(repo, scope or {"a": ["a/**"], "b": ["b/**"]})
    batch.land("a", {"a/x.txt": "a"})
    batch.land("b", {"b/y.txt": "b"})
    return batch


def _verdict(batch: fx.BatchFixture, *, tracker: dict | None = None, evidence: dict | None = None) -> list[str]:
    fresh = tracker if tracker is not None else batch.tracker()
    built = evidence if evidence is not None else batch.evidence()
    return landing.check_batch_evidence(batch.repo, built, fx.head_of(batch.repo), fresh)


def test_batch_evidence_passes_for_members_prepared_at_successive_heads(tmp_path: Path) -> None:
    batch = _batch(tmp_path)

    assert batch.receipts["a"]["source_base"] == batch.start
    assert batch.receipts["b"]["source_base"] == batch.receipts["a"]["integration_head"] != batch.start
    assert _verdict(batch) == []


def test_batch_evidence_refuses_a_receipt_changed_since_the_evidence_was_built(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    evidence = batch.evidence()
    fresh = batch.tracker()
    fresh["receipts"]["a"]["verification"]["suite"] = "re-prepared"

    failures = _verdict(batch, tracker=fresh, evidence=evidence)

    assert any("receipts changed" in failure for failure in failures)


def test_batch_evidence_refuses_receipt_without_changed_paths(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    fresh = batch.tracker()
    del fresh["receipts"]["a"]["changed_files"]

    failures = _verdict(batch, tracker=fresh)

    assert "member a receipt does not have a valid changed_files list" in failures


def test_batch_evidence_refuses_a_receipt_whose_accepted_head_is_not_in_the_final_head(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.receipts["a"]["accepted_head"] = "c" * 40

    failures = _verdict(batch)

    assert any("member a accepted head is not an ancestor" in failure for failure in failures)


@pytest.mark.parametrize("member", ["a", "b"])
def test_batch_evidence_requires_a_rerun_for_every_member(tmp_path: Path, member: str) -> None:
    batch = _batch(tmp_path)
    batch.overlap("b", "a", ["a/x.txt"])
    evidence = batch.evidence()
    assert _verdict(batch, evidence=evidence) == []
    del evidence["current_acceptance"][member]

    failures = _verdict(batch, evidence=evidence)

    assert any(f"current acceptance is missing for member {member}" in failure for failure in failures)


@pytest.mark.parametrize("field", ["patch_digest", "head_tree"])
def test_batch_evidence_refuses_a_review_that_does_not_match_its_range_in_git(tmp_path: Path, field: str) -> None:
    batch = _batch(tmp_path)
    batch.receipts["a"]["verification"]["review"][field] = "0" * 32

    failures = _verdict(batch, evidence=batch.evidence())

    assert any("member a review does not match the patch and tree Git computes" in failure for failure in failures)


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("revision", "d" * 40, "not at the PR head"),
        ("suite", "weaker-suite", "not its own receipt verification"),
        ("command", ["true"], "not its own receipt verification"),
        ("status", "failed", "not passed and clean"),
        ("clean", False, "not passed and clean"),
        ("worktree", "/elsewhere", "outside the integration worktree"),
    ],
)
def test_batch_evidence_refuses_acceptance_that_is_not_the_members_own_pass_at_the_head(
    tmp_path: Path, key: str, value: object, expected: str
) -> None:
    batch = _batch(tmp_path)
    batch.overlap("b", "a", ["a/x.txt"])
    evidence = batch.evidence()
    evidence["current_acceptance"]["a"][key] = value

    failures = _verdict(batch, evidence=evidence)

    assert any(expected in failure for failure in failures)


@pytest.mark.parametrize("binding", ["tracker_head", "final_pr_head", "evidence_head"])
def test_batch_evidence_refuses_a_final_head_the_tracker_does_not_bind(tmp_path: Path, binding: str) -> None:
    batch = _batch(tmp_path)
    evidence = batch.evidence()
    fresh = batch.tracker()
    earlier = batch.receipts["a"]["integration_head"]
    if binding == "tracker_head":
        fresh["integration_head"] = earlier
    elif binding == "final_pr_head":
        fresh["final_pr"]["head"] = earlier
    else:
        evidence["final_head"] = earlier

    assert _verdict(batch, tracker=fresh, evidence=evidence) != []


def test_batch_evidence_refuses_a_path_no_member_scope_covers(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.fix({"z/other.txt": "z"})

    failures = _verdict(batch)

    assert any("z/other.txt matches no member scope" in failure for failure in failures)


def test_batch_evidence_refuses_changed_files_that_differ_from_the_integration_diff(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    evidence = batch.evidence()
    evidence["changed_files"] = ["a/x.txt"]

    failures = _verdict(batch, evidence=evidence)

    assert any("differ from the recomputed integration diff" in failure for failure in failures)


@pytest.mark.parametrize("defect", ["missing", "findings", "other-range"])
def test_batch_evidence_refuses_a_missing_or_unusable_member_review(tmp_path: Path, defect: str) -> None:
    batch = _batch(tmp_path)
    evidence = batch.evidence()
    if defect == "missing":
        del evidence["member_reviews"]["a"]
    elif defect == "findings":
        evidence["member_reviews"]["a"]["outcome"] = "findings"
    else:
        evidence["member_reviews"]["a"] = evidence["member_reviews"]["b"]

    failures = _verdict(batch, evidence=evidence)

    assert any("member a" in failure and "review" in failure for failure in failures)


@pytest.mark.parametrize("outcome", ["clear", "not-reviewed", "override"])
def test_batch_evidence_accepts_every_landable_review_outcome(tmp_path: Path, outcome: str) -> None:
    batch = _batch(tmp_path)
    batch.receipts["a"]["verification"]["review"]["outcome"] = outcome
    evidence = batch.evidence()
    evidence["member_reviews"]["a"] = dict(batch.receipts["a"]["verification"]["review"])

    assert _verdict(batch, evidence=evidence) == []


def test_batch_evidence_passes_a_develop_merge_refresh_without_counting_its_files(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.develop_merge({"docs/dev.txt": "from develop"})
    evidence = batch.evidence()

    evidence["changed_files"].remove("docs/dev.txt")
    assert _verdict(batch, evidence=evidence) == []
    evidence["changed_files"] = sorted([*evidence["changed_files"], "docs/dev.txt"])
    assert any("differ from the recomputed" in failure for failure in _verdict(batch, evidence=evidence))


def test_batch_evidence_cannot_exempt_a_path_matching_only_an_older_develop_parent(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.develop_merge({"a/upstream.txt": "first develop version"})
    batch.develop_merge(
        {"a/upstream.txt": "latest develop version"}, resolutions={"a/upstream.txt": "first develop version"}
    )
    evidence = batch.evidence()

    assert _verdict(batch, evidence=evidence) == []
    evidence["changed_files"].remove("a/upstream.txt")
    assert any("differ from the recomputed" in failure for failure in _verdict(batch, evidence=evidence))


def test_batch_evidence_keeps_a_fix_owned_path_even_if_it_now_matches_develop(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.develop_merge({"a/upstream.txt": "from develop"})
    batch.fix({"a/upstream.txt": "leader change"})
    batch.fix({"a/upstream.txt": "from develop"})
    evidence = batch.evidence()

    assert _verdict(batch, evidence=evidence) == []
    evidence["changed_files"].remove("a/upstream.txt")
    assert any("differ from the recomputed" in failure for failure in _verdict(batch, evidence=evidence))


def test_batch_evidence_refuses_a_misrecorded_develop_parent(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    merge = batch.develop_merge({"a/upstream.txt": "from develop"})
    batch.log[-1]["merged_parent"] = batch.start

    failures = _verdict(batch)
    assert any(merge in message and "recorded develop parent" in message for message in failures)


def test_batch_evidence_counts_the_files_of_a_recorded_fix_advance(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.fix({"b/fix.txt": "fixed"})
    evidence = batch.evidence()

    assert "b/fix.txt" in evidence["changed_files"]
    assert _verdict(batch, evidence=evidence) == []
    evidence["changed_files"].remove("b/fix.txt")
    assert any("differ from the recomputed" in failure for failure in _verdict(batch, evidence=evidence))


def test_batch_evidence_passes_a_net_reversion_recorded_by_a_fix_advance(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.fix({"a/x.txt": None})
    evidence = batch.evidence()

    assert "a/x.txt" not in evidence["changed_files"]
    assert _verdict(batch, evidence=evidence) == []
    del evidence["current_acceptance"]["a"]
    assert any("missing for member a" in failure for failure in _verdict(batch, evidence=evidence))


def test_batch_evidence_refuses_v1_receipts(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.receipts["a"]["schema"] = "prepared_work_v1"

    failures = _verdict(batch)

    assert any("member a lacks a prepared_work_v2 receipt" in failure for failure in failures)


def test_batch_evidence_refuses_another_schema_or_batch(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    evidence = batch.evidence()
    evidence["schema"] = "benchbox_batch_evidence_v1"
    evidence["batch_id"] = "other"

    failures = _verdict(batch, evidence=evidence)

    assert any("schema" in failure for failure in failures)
    assert any("different batch" in failure for failure in failures)


def test_batch_evidence_refuses_a_checkout_that_is_not_at_the_final_head(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    evidence = batch.evidence()
    fx.git(batch.repo, "checkout", "-q", "--detach", batch.receipts["a"]["integration_head"])

    failures = landing.check_batch_evidence(batch.repo, evidence, evidence["final_head"], batch.tracker())

    assert any("checkout HEAD is not the PR head" in failure for failure in failures)


def test_read_batch_tracker_pages_every_oversized_section(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    tracker = batch.tracker()
    tracker["integration_log"] += [
        {"seq": index, "kind": "fix", "head": "e" * 40, "changed_files": [f"b/f{index}.txt"]} for index in range(1, 200)
    ]
    show = fx.FakeBatchShow(tracker)

    read = landing.read_batch_tracker("b", show)
    assert {key: value for key, value in read.items() if key != "rev"} == tracker
    assert any("--offset" in call and call[call.index("--offset") + 1] != "0" for call in show.calls)


def test_read_batch_tracker_refuses_unknown_batches_and_unparseable_output(tmp_path: Path) -> None:
    show = fx.FakeBatchShow(_batch(tmp_path).tracker())

    with pytest.raises(landing.LandingError, match="unknown batch"):
        landing.read_batch_tracker("other", show)
    with pytest.raises(landing.LandingError, match="unparseable"):
        landing.read_batch_tracker("b", lambda _cmd: (0, "not json"))


def test_read_batch_tracker_refuses_a_section_read_after_the_revision_moved(tmp_path: Path) -> None:
    show = fx.FakeBatchShow(_batch(tmp_path).tracker())

    def moving(cmd: list[str]) -> tuple[int, str]:
        result = show(cmd)
        show.rev = "rev-2"
        return result

    with pytest.raises(landing.LandingError, match="revision moved"):
        landing.read_batch_tracker("b", moving)


def test_batch_lifecycle_is_readable_while_the_tracker_keeps_moving(tmp_path: Path) -> None:
    show = fx.FakeBatchShow({**_batch(tmp_path).tracker(), "lifecycle": "aborted"})

    def moving(cmd: list[str]) -> tuple[int, str]:
        result = show(cmd)
        show.rev += "x"
        return result

    assert landing.read_batch_lifecycle("b", moving) == "aborted"


def test_batch_lifecycle_refuses_a_stale_cached_read(tmp_path: Path) -> None:
    show = fx.FakeBatchShow({**_batch(tmp_path).tracker(), "lifecycle": "aborted"}, stale=True)

    with pytest.raises(landing.LandingError, match="stale or unrevisioned"):
        landing.read_batch_lifecycle("b", show)


def test_read_batch_tracker_refuses_a_stale_cached_read(tmp_path: Path) -> None:
    show = fx.FakeBatchShow(_batch(tmp_path).tracker(), stale=True)

    with pytest.raises(landing.LandingError, match="stale or unrevisioned"):
        landing.read_batch_tracker("b", show)


def test_read_batch_tracker_refuses_a_read_without_a_revision(tmp_path: Path) -> None:
    tracker = _batch(tmp_path).tracker()

    def unrevisioned(_cmd: list[str]) -> tuple[int, str]:
        return 0, json.dumps({"ok": True, "data": {"batch_id": "b", "sections": {}}})

    with pytest.raises(landing.LandingError, match="stale or unrevisioned"):
        landing.read_batch_tracker("b", unrevisioned)
    assert tracker["batch_id"] == "b"


def _long_tracker(tmp_path: Path) -> dict:
    tracker = _batch(tmp_path).tracker()
    tracker["integration_log"] += [
        {"seq": index, "kind": "fix", "head": "e" * 40, "changed_files": [f"b/f{index}.txt"]} for index in range(1, 200)
    ]
    return tracker


@pytest.mark.parametrize(
    "override",
    [
        {"stale": True},
        {"cached_rev": "rev-1"},
        {"rev": "rev-0"},
        {"rev": fx._DROP},
        {"window": 7},
        {"window": fx._DROP},
        {"continuation": {"offset": 0, "rev": "rev-1"}},
        {"continuation": {"offset": 10**9, "rev": "rev-1"}},
        {"continuation": {"offset": 6000, "rev": "rev-9"}},
        {"continuation": "next"},
    ],
)
def test_read_batch_tracker_refuses_a_stale_or_malformed_continuation_page(tmp_path: Path, override: dict) -> None:
    show = fx.FakeBatchShow(_long_tracker(tmp_path), page_overrides=override)

    with pytest.raises(landing.LandingError):
        landing.read_batch_tracker("b", show)


def test_read_batch_tracker_refuses_a_page_that_never_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(landing, "MAX_TRACKER_WINDOWS", 2)
    show = fx.FakeBatchShow(_long_tracker(tmp_path))

    with pytest.raises(landing.LandingError, match="exceeds the read bound"):
        landing.read_batch_tracker("b", show)


def test_a_tracker_command_that_cannot_start_is_a_landing_error() -> None:
    with pytest.raises(landing.LandingError, match="cannot run the tracker read"):
        landing._tracker_stdout(["/nonexistent/tractable"])


def test_a_tracker_command_that_outlives_its_timeout_is_a_landing_error() -> None:
    with pytest.raises(landing.LandingError, match="cannot run the tracker read"):
        landing._tracker_stdout([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)


def _capability(**overrides: object) -> dict:
    batch_capability = {
        "version": 2,
        "receipt_schema": "prepared_work_v2",
        "store_schema_version": 4,
        "supported_schema_versions": [1, 2, 3, 4],
    }
    batch_capability.update(overrides)
    return {"runtime": {"tractable_batch": batch_capability, "mcp_handshake": {"result": "pass"}}}


def _ready_batch(tmp_path: Path, rollout: dict | None) -> fx.BatchFixture:
    repo = _repo(tmp_path / "r")
    if rollout is not None:
        fx.write_commit(repo, {"_project/analysis/batch-rollout-evidence.json": json.dumps(rollout)}, "record runtime")
    batch = fx.BatchFixture(repo, {"a": ["a/**"], "b": ["b/**"]})
    batch.land("a", {"a/x.txt": "a"})
    batch.land("b", {"b/y.txt": "b"})
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=repo, check=True, capture_output=True)
    return batch


def _ready(batch: fx.BatchFixture, tracker: object, evidence: dict | None) -> list[str]:
    head = fx.head_of(batch.repo)
    ready = _evidence(
        head,
        repository="o/r",
        branch="feat/x",
        pr_number=7,
        worktree=str(batch.repo),
        require_batch=True,
        batch_evidence=evidence,
    )

    def read(_batch_id: str) -> dict:
        if isinstance(tracker, Exception):
            raise tracker
        assert isinstance(tracker, dict)
        return tracker

    return landing.ready_failures(
        _identity(batch.repo, head),
        head,
        ready,
        batch.repo,
        read,
        discover=lambda *args, **kwargs: (fx.BATCH_ID, "rev-1"),
    )


def test_batch_ready_passes_with_the_v2_capability_and_a_fresh_matching_tracker(tmp_path: Path) -> None:
    batch = _ready_batch(tmp_path, _capability())

    assert _ready(batch, batch.tracker(), batch.evidence()) == []


@pytest.mark.parametrize(
    "capability",
    [
        _capability(version=1),
        _capability(receipt_schema="prepared_work_v1"),
        _capability(store_schema_version=3, supported_schema_versions=[1, 2, 3]),
        {"runtime": {"schema_version": 3, "prepared_receipt_schema": "prepared_work_v1"}},
        None,
    ],
)
def test_batch_ready_refuses_a_runtime_without_the_v2_capability(tmp_path: Path, capability: dict | None) -> None:
    batch = _ready_batch(tmp_path, capability)

    failures = _ready(batch, batch.tracker(), batch.evidence())

    assert any("tractable_batch version 2" in failure for failure in failures)


def test_batch_ready_refuses_when_the_tracker_cannot_be_read(tmp_path: Path) -> None:
    batch = _ready_batch(tmp_path, _capability())

    failures = _ready(batch, landing.LandingError("cannot read tracker batch b: offline"), batch.evidence())

    assert any("offline" in failure for failure in failures)


def test_batch_ready_requires_the_evidence_file(tmp_path: Path) -> None:
    batch = _ready_batch(tmp_path, _capability())

    failures = _ready(batch, batch.tracker(), None)

    assert any("batch evidence is required" in failure for failure in failures)


def test_batch_ready_refuses_evidence_for_another_branch_or_repository(tmp_path: Path) -> None:
    batch = _ready_batch(tmp_path, _capability())
    evidence = batch.evidence()
    evidence["integration_branch"] = "feat/other"
    evidence["repository"] = "o/other"

    failures = _ready(batch, batch.tracker(), evidence)

    assert any("repository does not match" in failure for failure in failures)
    assert any("integration branch does not match" in failure for failure in failures)


def test_batch_evidence_file_is_loaded_relative_to_the_checkout(tmp_path: Path) -> None:
    (tmp_path / "evidence.json").write_text('{"schema": "x"}', encoding="utf-8")

    assert landing._load_batch_evidence(tmp_path, "evidence.json") == {"schema": "x"}
    assert landing._load_batch_evidence(tmp_path, None) is None
    with pytest.raises(landing.LandingError, match="unreadable batch evidence"):
        landing._load_batch_evidence(tmp_path, "missing.json")


def _ready_with(tmp_path: Path, mutate) -> list[str]:
    batch = _ready_batch(tmp_path, _capability())
    tracker = batch.tracker()
    mutate(tracker)
    return _ready(batch, tracker, batch.evidence())


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda tracker: tracker.update(lifecycle="aborted"), "not active"),
        (lambda tracker: tracker["final_pr"].update(number=99), "is not bound to PR"),
        (lambda tracker: tracker.update(integration_branch="feat/other"), "integration branch"),
    ],
)
def test_batch_ready_refuses_a_tracker_that_does_not_describe_this_pr(tmp_path: Path, mutate, message: str) -> None:
    failures = _ready_with(tmp_path, mutate)

    assert any(message in failure for failure in failures)


def _smuggle_into_a_develop_merge(batch: fx.BatchFixture, path: str, text: str) -> None:
    batch.develop_merge({"docs/dev.txt": "from develop"})
    fx.write_commit(batch.repo, {path: text}, "leader edit")
    batch.log[-1]["head"] = fx.head_of(batch.repo)
    batch.log[-1]["changed_files"] = sorted([*batch.log[-1]["changed_files"], path])


def test_batch_evidence_refuses_a_leader_edit_labelled_as_a_develop_merge(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    _smuggle_into_a_develop_merge(batch, "z/smuggled.txt", "not from develop")

    failures = _verdict(batch)

    assert any("not a two-parent merge" in failure for failure in failures)


def test_batch_evidence_keeps_a_later_leader_edit_of_a_develop_path_subject_to_scope(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.develop_merge({"docs/dev.txt": "from develop"})
    fx.write_commit(batch.repo, {"docs/dev.txt": "edited by the leader"}, "leader edit")
    batch.log.append(
        {"seq": len(batch.log), "kind": "fix", "head": fx.head_of(batch.repo), "changed_files": [], "previous_head": ""}
    )
    failures = _verdict(batch)

    assert any("docs/dev.txt matches no member scope" in failure for failure in failures)


def test_batch_evidence_refuses_a_develop_merge_whose_parent_is_not_on_develop(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.develop_merge({"docs/dev.txt": "from develop"})
    fx.git(batch.repo, "update-ref", "refs/remotes/origin/develop", batch.start)

    failures = _verdict(batch)

    assert any("merged parent is not an ancestor of origin/develop" in failure for failure in failures)


def test_batch_evidence_refuses_a_review_bound_to_an_untrusted_commit(tmp_path: Path) -> None:
    batch = _batch(tmp_path)
    batch.receipts["a"]["verification"]["review"]["trusted_sha"] = batch.receipts["a"]["integration_head"]
    evidence = batch.evidence()
    evidence["member_reviews"]["a"] = dict(batch.receipts["a"]["verification"]["review"])

    failures = _verdict(batch, evidence=evidence)

    assert any("member a review names no trusted commit" in failure for failure in failures)


def _mode_evidence(**over: object) -> landing.ReadyEvidence:
    return _evidence(repository="o/r", branch="feat/x", pr_number=7, pr_node_id="PR_7", **over)


def _mode_failures(tmp_path: Path, evidence: landing.ReadyEvidence, discover) -> list[str]:
    repo = _repo(tmp_path / "r")
    head = fx.head_of(repo)
    return landing.batch_mode_failures(evidence, repo, _identity(repo, head), head, lambda _id: {}, discover=discover)


def test_a_serial_delivery_mode_on_a_registered_pr_fails(tmp_path: Path) -> None:
    failures = _mode_failures(
        tmp_path, _mode_evidence(declared_delivery_mode="serial"), lambda *a, **k: (fx.BATCH_ID, "rev-1")
    )

    assert any("delivery_mode=serial" in failure for failure in failures)


def test_an_ordinary_pr_asserted_as_batch_is_refused(tmp_path: Path) -> None:
    failures = _mode_failures(tmp_path, _mode_evidence(require_batch=True), lambda *a, **k: (None, "rev-1"))

    assert any("not a registered batch PR" in failure for failure in failures)


def test_an_ordinary_pr_without_the_assertion_passes_discovery_with_no_batch_evidence(tmp_path: Path) -> None:
    assert _mode_failures(tmp_path, _mode_evidence(), lambda *a, **k: (None, "rev-1")) == []


def test_a_tracker_outage_during_discovery_refuses_readiness(tmp_path: Path) -> None:
    def outage(*_args: object, **_kwargs: object) -> tuple[str | None, str]:
        raise landing.LandingError("tracker unreachable")

    failures = _mode_failures(tmp_path, _mode_evidence(), outage)

    assert failures == ["authoritative tracker batch discovery failed: tracker unreachable"]
