from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tests.unit.scripts.test_cloud_handoff import SHA, _git, _with_bare_origin, handoff

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("phase", "age", "expected", "reason"),
    [
        ("launch", 0, 300, "missing heartbeat"),
        ("workspace", 0, 300, "missing heartbeat"),
        ("bootstrap", 580, 20, "bootstrap timeout"),
        ("preflight", 0, 300, "missing heartbeat"),
        ("publication", 5399, 1, "overall timeout"),
    ],
)
def test_wait_respects_persisted_deadlines(monkeypatch, capsys, phase, age, expected, reason):
    clock = [0.0]
    monkeypatch.setattr(handoff, "monotonic", lambda: clock[0])
    monkeypatch.setattr(handoff, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: 10000 + int(clock[0]))
    state = handoff._initial("codex", SHA, "fix/example")
    state = replace(state, phase=phase, since=10000 - age, started=10000 - age)
    monkeypatch.setattr(handoff, "read_report", lambda sha: ("oid", state.message()))
    assert handoff.wait(SHA, 150, 600) == 3
    assert clock[0] == expected
    detail = json.loads(capsys.readouterr().err.split("failure_detail: ")[1])
    assert detail["reason"] == reason
    assert detail["elapsed_seconds"] == age + expected
    assert not detail["retry_safe"]
    assert detail["phase"] == phase


def test_healthy_preflight_runs_thirty_minutes_without_stalling(monkeypatch, capsys):
    clock = [0]
    monkeypatch.setattr(handoff, "monotonic", lambda: clock[0])
    monkeypatch.setattr(handoff, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: 10000 + int(clock[0]))
    state = replace(handoff._initial("codex", SHA, "fix/example"), phase="preflight")

    def read(sha):
        if clock[0] >= 1800:
            return "final", state.message("failure: real test failure")
        return str(clock[0]), state.advance("preflight").message()

    monkeypatch.setattr(handoff, "read_report", read)
    monkeypatch.setattr(handoff, "_run", lambda *args: "")
    assert handoff.wait(SHA, 90, 60) == 1
    assert clock[0] == 1800
    output = capsys.readouterr()
    assert "real test failure" in output.out
    assert '"last_completed": "bootstrap"' in output.err


def test_stage_lease_preserves_session_and_refuses_duplicates(tmp_path: Path, monkeypatch):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    state = handoff._initial("codex", sha, "fix/example").advance("workspace", "Codex test-thread")
    handoff.push_report(sha, state.message())
    from scripts import cloud_stage

    assert cloud_stage.run(sha, state.attempt, "bootstrap", []) == 0
    oid, message = handoff.read_report(sha)
    assert "Session: Codex test-thread" in message
    assert handoff.progress.parse(message, sha).completed == "bootstrap"
    cloud_stage.run(sha, state.attempt, "pulse", [])
    oid, _ = handoff.read_report(sha)
    with pytest.raises(handoff.HandoffError, match="already started"):
        cloud_stage.run(sha, state.attempt, "bootstrap", [])
    assert handoff.read_report(sha)[0] == oid
    handoff.push_report(sha, "error: stopped", oid)
    with pytest.raises(handoff.HandoffError, match="no matching pending"):
        cloud_stage.run(sha, state.attempt, "preflight", ["false"])
    assert handoff.read_report(sha)[1] == "error: stopped"


def test_missed_checkout_update_allows_matching_bootstrap(tmp_path, monkeypatch):
    from scripts import cloud_stage

    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    state = handoff._initial("claude", sha, "fix/example")
    handoff.push_report(sha, state.message())
    with pytest.raises(handoff.HandoffError, match="matching pending"):
        cloud_stage.run(sha, "other", "bootstrap", [])
    cloud_stage.run(sha, state.attempt, "bootstrap", [])
    assert handoff.progress.parse(handoff.read_report(sha)[1], sha).phase == "bootstrap"


def test_lost_heartbeat_and_read_do_not_renew_or_abort_healthy_child(monkeypatch):
    from scripts import cloud_stage

    state = replace(handoff._initial("claude", SHA, "fix/example"), phase="preflight")

    def offline(*args):
        raise handoff.HandoffError("unreachable")

    monkeypatch.setattr(cloud_stage, "push_report", offline)
    monkeypatch.setattr(cloud_stage, "_poll_report", offline)
    assert cloud_stage._heartbeat("old", state) == ("old", state)
    monkeypatch.setattr(cloud_stage, "_poll_report", lambda *args: ("final", "error: interrupted"))
    with pytest.raises(handoff.HandoffError, match="matching pending"):
        cloud_stage._heartbeat("old", state)


def test_success_disarms_stale_checkout_watchdog(monkeypatch):
    state = handoff._initial("codex", SHA, "fix/example").advance("workspace")
    monitor = handoff._CodexWatch(state, 1800)
    waits = []

    def wait(seconds):
        waits.append(seconds)
        return len(waits) == 2

    monkeypatch.setattr(monitor.stopped, "wait", wait)
    monkeypatch.setattr(handoff, "_poll_report", lambda *args: ("oid", state.message("success: PR #421 opened")))
    monitor.watch(None)
    assert waits[1] > 1700
    assert not monitor.expiry


def test_worker_that_missed_session_push_keeps_live_thread(monkeypatch):
    initial = handoff._initial("codex", SHA, "fix/example")
    monitor = handoff._CodexWatch(initial, 1800)
    monitor.state = initial.advance("workspace", "Codex live")
    worker = initial.advance("workspace").on_worker().advance("bootstrap")
    reports = iter([initial.message(), worker.message(), worker.message("success: PR #421 opened")])
    monkeypatch.setattr(handoff, "_poll_report", lambda *args: ("oid", next(reports)))
    monkeypatch.setattr(monitor.stopped, "wait", lambda seconds: seconds > 15)
    monitor.watch(None)
    assert monitor.state.phase == "bootstrap"
    assert monitor.state.session == "Codex live"
    assert not monitor.expiry


def test_recovery_has_bounded_time_after_workspace_heartbeat_expires(monkeypatch):
    state = handoff._initial("codex", SHA, "fix/example").advance("workspace", "Codex live")
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: state.started + handoff.progress.OVERALL - 7)
    monitor = handoff._CodexWatch(state, handoff.progress.IDLE)
    waits = []
    monkeypatch.setattr(monitor.stopped, "wait", lambda seconds: waits.append(seconds) is None)
    monitor.watch(None)
    assert waits == [7]
    assert not monitor.expiry


def test_stage_success_survives_lost_completion_push(tmp_path, monkeypatch):
    from scripts import cloud_stage

    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    state = replace(handoff._initial("codex", sha, "fix/example"), phase="publication")
    handoff.push_report(sha, state.message())
    with monkeypatch.context() as patch:

        def offline(*args):
            raise handoff.HandoffError("offline")

        patch.setattr(cloud_stage, "push_report", offline)
        cloud_stage._complete(state)
    assert cloud_stage.run(sha, state.attempt, "pulse", []) == 0
    assert handoff.progress.parse(handoff.read_report(sha)[1], sha).completed == "publication"


def test_lost_heartbeat_is_recognised_after_network_recovers(monkeypatch):
    from scripts import cloud_stage

    state = replace(handoff._initial("claude", SHA, "fix/example"), phase="preflight")
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: state.started + 120)
    prior = replace(state, updated=state.started + 60)

    def missed_lease(*args):
        raise handoff.HandoffError("lease refused")

    monkeypatch.setattr(cloud_stage, "push_report", missed_lease)
    monkeypatch.setattr(cloud_stage, "_poll_report", lambda *args: ("prior", prior.message()))
    assert cloud_stage._heartbeat("old", state) == ("prior", prior)


def test_completed_bootstrap_has_a_fresh_interstage_budget():
    state = replace(handoff._initial("claude", SHA, "fix/example"), phase="bootstrap")
    completed = replace(state, done=True, updated=state.started + 599)
    assert completed.remaining(state.started + 600) == (299, "missing heartbeat")


def test_expired_bootstrap_can_report_failure_without_restarting(tmp_path, monkeypatch):
    from scripts import cloud_stage

    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    state = handoff._initial("codex", sha, "fix/example").advance("workspace")
    handoff.push_report(sha, state.message())

    def expire(*args):
        raise handoff.HandoffError("stage expired")

    monkeypatch.setattr(cloud_stage, "supervise", expire)
    with pytest.raises(handoff.HandoffError, match="stage expired"):
        cloud_stage.run(sha, state.attempt, "bootstrap", ["false"])
    cloud_stage.run(sha, state.attempt, "pulse", [])
    failed = handoff.progress.parse(handoff.read_report(sha)[1], sha)
    assert failed.failed and failed.completed == "checkout"
    with pytest.raises(handoff.HandoffError, match="did not complete"):
        cloud_stage.run(sha, state.attempt, "preflight", ["false"])


def test_failed_stage_allows_reporting_but_not_publication(tmp_path, monkeypatch):
    from scripts import cloud_stage

    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    state = replace(handoff._initial("claude", sha, "fix/example"), phase="preflight")
    handoff.push_report(sha, state.message())
    cloud_stage._complete(state, 2)
    cloud_stage.run(sha, state.attempt, "pulse", [])
    failed = handoff.progress.parse(handoff.read_report(sha)[1], sha)
    assert failed.failed and failed.completed == "bootstrap"
    with pytest.raises(handoff.HandoffError, match="did not complete"):
        cloud_stage.run(sha, state.attempt, "publication", ["false"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stop_terminates_ignoring_descendant_when_wrapper_exits():
    from scripts import cloud_stage

    with subprocess.Popen(
        ["sh", "-c", """(trap '' TERM; echo ready; exec sleep 30) & wait"""],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        assert proc.stdout.readline().strip() == "ready"
        cloud_stage._stop(proc)
        stdout, _ = proc.communicate(timeout=3)
        assert not stdout
        assert proc.returncode != 0


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_bootstrap_deadline_does_not_move_with_wall_clock(tmp_path, monkeypatch, jump):
    from scripts import cloud_stage

    state = replace(handoff._initial("claude", SHA, "fix/example"), phase="bootstrap").on_worker()
    ticks = [0]
    monkeypatch.setattr(cloud_stage, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: state.started + (jump if ticks[0] else 0))
    monkeypatch.setattr(handoff.progress, "HEARTBEAT", 0.005)

    def heartbeat(oid, previous):
        ticks[0] += 60
        return str(ticks[0]), previous.advance("bootstrap")

    monkeypatch.setattr(cloud_stage, "_heartbeat", heartbeat)
    with pytest.raises(handoff.HandoffError, match="expired"):
        cloud_stage.supervise(state, "initial", [sys.executable, "-c", "import time; time.sleep(2)"])
    assert ticks[0] == 600


@pytest.mark.parametrize("offset", [-6000, 6000])
def test_separate_worker_clock_does_not_move_caller_deadline(monkeypatch, offset):
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: 10000)
    state = handoff._initial("codex", SHA, "fix/example").advance("workspace")
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: 10000 + offset)
    state = state.on_worker().advance("bootstrap")
    monkeypatch.setattr(handoff.progress, "timestamp", lambda: 10000)
    received = handoff.progress.parse(state.message(), SHA)
    assert received.remaining(10010) == (300, "missing heartbeat")
    assert received.remaining(15399) == (1, "overall timeout")
    assert received.remaining(10000 + offset + 299, worker=True) == (1, "missing heartbeat")


def test_workspace_pulse_preserves_attempt_and_allows_bootstrap(tmp_path, monkeypatch):
    from scripts import cloud_stage

    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    state = handoff._initial("codex", sha, "fix/example").advance("workspace")
    handoff.push_report(sha, state.message())
    cloud_stage.run(sha, state.attempt, "pulse", [])
    observed = handoff.progress.parse(handoff.read_report(sha)[1], sha)
    assert observed.worker_start > 0 and observed.phase == "workspace"
    cloud_stage.run(sha, state.attempt, "bootstrap", [])
    assert handoff.progress.parse(handoff.read_report(sha)[1], sha).completed == "bootstrap"


def test_first_progress_push_uses_configured_identity_in_fresh_clone(tmp_path, monkeypatch):
    from scripts import cloud_stage

    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BENCHBOX_EPHEMERAL_CLONE", "1")
    monkeypatch.setenv("BENCHBOX_GIT_NAME", "Builder Owner")
    monkeypatch.setenv("BENCHBOX_GIT_EMAIL", "owner@example.test")
    for field in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(field, raising=False)
    sha = _git(repo, "rev-parse", "HEAD")
    state = handoff._initial("claude", sha, "fix/example").advance("workspace")
    handoff.push_report(sha, state.message())
    _git(repo, "config", "--local", "user.name", "Claude")
    cloud_stage._pin_identity()
    cloud_stage.run(sha, state.attempt, "pulse", [])
    oid, _ = handoff.read_report(sha)
    assert _git(repo, "show", "-s", "--format=%an <%ae>", oid) == "Builder Owner <owner@example.test>"
    monkeypatch.delenv("BENCHBOX_GIT_EMAIL")
    with pytest.raises(handoff.HandoffError, match="human cloud Git identity"):
        cloud_stage._pin_identity()


def test_wrong_attempt_cannot_continue_a_wait(monkeypatch):
    state = handoff._initial("codex", SHA, "fix/example")
    reports = iter([("first", state.message()), ("next", replace(state, attempt="f" * 32).message())])
    monkeypatch.setattr(handoff, "read_report", lambda sha: next(reports))
    with pytest.raises(handoff.HandoffError, match="attempt changed"):
        handoff.wait(SHA, 90, 0)
