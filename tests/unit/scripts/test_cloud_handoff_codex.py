from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.unit.scripts.test_cloud_handoff import SHA, _git, _with_bare_origin, handoff

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform == "win32", reason="The Codex stub is a POSIX executable"),
]

THREAD = "6b32678b-f770-83e9-8b87-982a3725018b"
ENVIRONMENT = f"{THREAD}~asenvcfg_{'a' * 32}"
STARTED = "echo '" + json.dumps({"type": "thread.started", "thread_id": THREAD}) + "'"
COMPLETED = 'echo \'{"type":"turn.completed"}\''
FAILED = 'echo \'{"type":"turn.failed"}\''


def _codex_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    bin_dir = tmp_path / "codex-bin"
    bin_dir.mkdir()
    calls = tmp_path / "codex-args"
    monkeypatch.setenv(handoff.CODEX_ENV, ENVIRONMENT)
    monkeypatch.setenv("RESUME_FLAGS", "--cloud --json")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setenv("ACCOUNT_KIND", "chatgpt")
    monkeypatch.setenv("INCLUDED_CREDITS", "false")
    reset = int(datetime.now(UTC).timestamp()) + 3600
    stub = bin_dir / "codex"
    stub.write_text(
        '#!/bin/sh\nif [ "$1" = login ]; then echo "Logged in using ChatGPT" >&2; exit 0; fi\n'
        'if [ "$1" = app-server ]; then\n'
        '  read -r init; echo \'{"id":1,"result":{}}\'\n'
        "  read -r ready; read -r login\n"
        '  printf \'{"id":2,"result":{"account":{"type":"%s"}}}\\n\' "$ACCOUNT_KIND"\n'
        "  read -r limits || exit 1\n"
        '  printf \'{"id":3,"result":{"ordinaryUsageAllowed":true,"rateLimits":{"limitId":"codex",'
        '"credits":{"hasCredits":%s,"unlimited":false},"primary":{"windowDurationMins":10080,'
        '"usedPercent":10,"resetsAt":%s}}}}\\n\' "$INCLUDED_CREDITS" '
        f"{reset}\n  exit 0\nfi\n"
        'if [ "$2" = --help ]; then echo "--cloud --json --env"; exit 0; fi\n'
        'if [ "$2" = resume ] && [ "$3" = --help ]; then echo "$RESUME_FLAGS"; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{calls}"\n{body}\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return calls


def _codex_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda _url: "BenchBox-dev/benchbox")
    monkeypatch.setattr(handoff, "refuse_fork_branch", lambda *_args: None)
    return repo, _git(repo, "rev-parse", "HEAD")


def test_codex_start_pushes_the_branch_and_links_the_session(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, sha = _codex_repo(tmp_path, monkeypatch)
    calls = _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{COMPLETED}")
    assert handoff.main(["start", "--provider", "codex", "--effort", "medium"]) == 2
    assert "omit EFFORT" in capsys.readouterr().err
    with monkeypatch.context() as unset:
        unset.delenv(handoff.CODEX_ENV)
        assert handoff.main(["start", "--provider", "codex"]) == 2
    assert f"set {handoff.CODEX_ENV}" in capsys.readouterr().err
    assert not _git(repo, "ls-remote", "origin")
    assert not calls.exists()

    monkeypatch.setattr(handoff, "_usage_reset", lambda: pytest.fail("Codex must not check Claude usage"))
    assert handoff.main(["start", "--provider", "codex", "--model", "gpt-x"]) == 2
    args = calls.read_text(encoding="utf-8").splitlines()
    assert args[:7] == ["exec", "--cloud", "--json", "--env", ENVIRONMENT, "--model", "gpt-x"]
    sent_prompt = "\n".join(args[7:])
    assert f"refs/heads/cloud-handoff/{sha}" in sent_prompt
    assert "preflight env " in sent_prompt
    assert "Confirm privately that origin is the GitHub repository BenchBox-dev/benchbox." in sent_prompt
    assert "A new pull request needs a reachable gateway, pinned omp and a classifier key." in sent_prompt
    assert 'BENCHBOX_GIT_EMAIL="$(git log -1 --format=%ae)" make cloud-bootstrap' in sent_prompt
    assert f"printf '%s  %s\\n' {handoff.CODEX_GH_SHA256}" in sent_prompt
    assert f"mkdir -p {handoff.CODEX_GH_DIR} && gh release download" in sent_prompt
    assert "--clobber" in sent_prompt
    assert "CLAUDE_CODE_SESSION_ID" not in sent_prompt
    for target in ("pr-preflight", "pr-open"):
        assert f"BENCHBOX_EPHEMERAL_CLONE=1 BENCHBOX_HEAVY_MIN_FREE_DISK_GIB=5 make {target}" in sent_prompt

    branch = _git(repo, "branch", "--show-current")
    assert _git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0] == sha
    report = handoff.read_report(sha)
    assert report is not None
    assert report[1].startswith("pending: Codex ")
    assert THREAD in report[1]
    output = capsys.readouterr()
    assert f"ACTION=wait SHA={sha}" in output.out
    assert "ended with a pending report" in output.err

    handoff.push_report(sha, "pending: Codex preflight running", report[0])
    pending = handoff.read_report(sha)
    assert pending is not None

    def finish(_seconds: float) -> None:
        handoff.push_report(sha, "failure: preflight failed", pending[0])

    monkeypatch.setattr(handoff, "sleep", finish)
    assert handoff.wait(sha, 90, 60) == 1
    assert "failure: preflight failed" in capsys.readouterr().out
    assert handoff.read_report(sha) is None


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(STARTED, id="missing-completion"),
        pytest.param(f"echo not-json\n{STARTED}\n{COMPLETED}", id="malformed"),
        pytest.param(f"{STARTED}\n{COMPLETED}\n{COMPLETED}", id="duplicate-completion"),
        pytest.param(f"{STARTED}\n{FAILED}\n{COMPLETED}", id="failed-then-completed"),
        pytest.param(f"{STARTED}\n{COMPLETED}\nexit 1", id="nonzero-exit"),
        pytest.param(f"{STARTED}\n{STARTED}\n{COMPLETED}", id="duplicate-session"),
        pytest.param('echo \'{"type":"thread.started","thread_id":"invalid-id"}\'\n' + COMPLETED, id="invalid-session"),
    ],
)
def test_codex_stream_fails_without_confirmed_completion(tmp_path: Path, monkeypatch, body: str) -> None:
    _codex_stub(tmp_path, monkeypatch, body)
    monkeypatch.setattr(handoff, "push_report", lambda *_args: SHA)
    with pytest.raises(handoff.HandoffError, match=f"ACTION=wait SHA={SHA} before starting another"):
        handoff.run_codex(handoff.codex_command("publish"), SHA)


@pytest.mark.parametrize(
    "hang",
    [
        pytest.param("sleep 30", id="child-holds-the-output-open"),
        pytest.param("exec >&-\nsleep 30", id="output-closed-early"),
    ],
)
def test_codex_run_stops_at_its_time_limit(tmp_path: Path, monkeypatch, hang: str) -> None:
    _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{hang}\n{COMPLETED}")
    monkeypatch.setattr(handoff, "push_report", lambda *_args: SHA)
    started = time.monotonic()
    reason = "without a confirmed completion" if hang.startswith("exec") else "-minute limit"
    with pytest.raises(handoff.HandoffError, match=f"{THREAD} ended.*{reason}.*ACTION=wait SHA={SHA}"):
        handoff.run_codex(handoff.codex_command("publish"), SHA, timeout=0.6)
    assert time.monotonic() - started < 15


def test_codex_start_keeps_reservation_after_an_unknown_outcome(tmp_path: Path, monkeypatch, capsys) -> None:
    _, sha = _codex_repo(tmp_path, monkeypatch)
    token = "ghp_" + "a1B2" * 9
    calls = _codex_stub(tmp_path, monkeypatch, f"echo 'Error: not signed in {token}' >&2\nexit 1")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    error = capsys.readouterr().err
    assert "no session ID received" in error
    assert "Error: not signed in" in error
    assert token not in error
    report = handoff.read_report(sha)
    assert report is not None
    assert handoff.progress.parse(report[1], sha).phase == "launch"
    calls.unlink()
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not calls.exists()


@pytest.mark.parametrize("event", ["turn.failed", "error"])
def test_terminal_error_stops_client_while_pipe_is_open(tmp_path, monkeypatch, event, capsys):
    failure = json.dumps({"type": event, "message": "private-provider-output"})
    _codex_stub(tmp_path, monkeypatch, f"{STARTED}\necho '{failure}'\nsleep 30")
    monkeypatch.setattr(handoff, "push_report", lambda *_args: SHA)
    started = time.monotonic()
    with pytest.raises(handoff.HandoffError, match="ACTION=wait"):
        handoff.run_codex(handoff.codex_command("publish"), SHA, timeout=10)
    assert time.monotonic() - started < 5
    error = capsys.readouterr().err
    assert "private-provider-output" not in error
    assert '"retry_safe": false' in error


def test_unrelated_first_command_does_not_start_checkout_budget(tmp_path, monkeypatch):
    _, sha = _codex_repo(tmp_path, monkeypatch)
    event = json.dumps({"type": "item.started", "item": {"type": "command_execution"}})
    action = f"echo '{event}'"
    _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{action}\n{COMPLETED}")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    state = handoff.progress.parse(handoff.read_report(sha)[1], sha)
    assert state.phase == "workspace"
    assert state.remaining(state.since + 120)[0] == 180


@pytest.mark.parametrize("result", ["missing", "failure", "error", "success"])
def test_stream_completion_needs_matching_success(tmp_path, monkeypatch, result, capsys):
    _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{COMPLETED}")
    _codex_repo(tmp_path, monkeypatch)
    state = handoff._initial("codex", SHA, "fix/example")
    final = state.advance("workspace", f"Codex {THREAD}")
    report = None if result == "missing" else ("oid", final.message(f"{result}: PR #123 opened"))
    monkeypatch.setattr(handoff, "push_report", lambda *args: SHA)
    monkeypatch.setattr(handoff, "_poll_report", lambda *args: report)
    if result == "success":
        handoff.run_codex(handoff.codex_command("publish"), SHA, state=state)
    else:
        with pytest.raises(handoff.HandoffError, match=result):
            handoff.run_codex(handoff.codex_command("publish"), SHA, state=state)
        detail = json.loads(capsys.readouterr().err.split("failure_detail: ")[1])
        assert detail["phase"] == "workspace"
        assert detail["last_completed"] == "launch"
        assert not detail["retry_safe"]


@pytest.mark.parametrize("value", ["ccarenv_running", "BenchBox", f"{THREAD}~asenvcfg_bad"])
def test_wrong_environment_never_pushes(tmp_path, monkeypatch, value, capsys):
    repo, _ = _codex_repo(tmp_path, monkeypatch)
    calls = _codex_stub(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setenv(handoff.CODEX_ENV, value)
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not calls.exists() and not _git(repo, "ls-remote", "origin")
    assert value not in capsys.readouterr().err


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    repo, sha = _codex_repo(tmp_path, monkeypatch)
    calls = _codex_stub(tmp_path, monkeypatch, f"{STARTED}\nexit 1")
    _git(repo, "push", "origin", "HEAD:refs/heads/develop")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    calls.unlink()
    oid, message = handoff.read_report(sha)
    state = handoff.progress.parse(message, sha)
    assert ENVIRONMENT not in message + handoff._binding_path(sha).read_text(encoding="utf-8")
    pull = {
        "number": 123,
        "headRefOid": sha,
        "headRefName": state.branch,
        "baseRefName": "develop",
        "isCrossRepository": False,
        "autoMergeRequest": None,
    }
    gh = tmp_path / "codex-bin" / "gh"
    gh.write_text(f"#!/bin/sh\necho '{json.dumps([pull])}'\n", encoding="utf-8")
    gh.chmod(0o755)
    return repo, calls, state, oid, gh, pull


@pytest.mark.parametrize(
    "problem",
    [
        "missing-develop",
        "missing-branch",
        "wrong-branch",
        "wrong-sha",
        "wrong-thread",
        "wrong-attempt",
        "wrong-provider",
        "different-environment",
        "missing-binding",
        "expired",
        "terminal",
        "wrong-pr",
        "armed",
        "fork",
        "ambiguous",
        "unsupported",
        "dirty",
    ],
)
def test_recovery_refuses_unverified_session(interrupted, monkeypatch, problem, capsys):
    repo, calls, state, oid, gh, pull = interrupted
    sha = state.sha
    if problem in ("missing-develop", "missing-branch"):
        _git(repo, "push", "origin", "--delete", "develop" if problem == "missing-develop" else state.branch)
    elif problem == "wrong-branch":
        _git(repo, "switch", "-c", "fix/other")
        _git(repo, "push", "origin", "fix/other")
    elif problem == "wrong-sha":
        sha = SHA
    elif problem in ("wrong-thread", "wrong-attempt", "wrong-provider"):
        changes = {
            "wrong-thread": {"session": f"Codex {THREAD[:-1]}0"},
            "wrong-attempt": {"attempt": "b" * 32},
            "wrong-provider": {"provider": "claude"},
        }
        handoff.push_report(sha, replace(state, **changes[problem]).message(), oid)
    elif problem == "different-environment":
        monkeypatch.setenv(handoff.CODEX_ENV, ENVIRONMENT[:-1] + "b")
    elif problem == "missing-binding":
        handoff._binding_path(sha).unlink()
    elif problem == "expired":
        monkeypatch.setattr(handoff.progress, "timestamp", lambda: state.started + handoff.progress.OVERALL)
    elif problem == "terminal":
        handoff.push_report(sha, state.message("failure: checkout failed"), oid)
    elif problem == "unsupported":
        monkeypatch.setenv("RESUME_FLAGS", "--json")
    elif problem == "dirty":
        (repo / "new").touch()
    else:
        pull.update(
            {
                "wrong-pr": {"headRefOid": SHA},
                "armed": {"autoMergeRequest": {}},
                "fork": {"isCrossRepository": True},
                "ambiguous": {},
            }[problem]
        )
        pulls = [pull, pull] if problem == "ambiguous" else [pull]
        gh.write_text(f"#!/bin/sh\necho '{json.dumps(pulls)}'\n", encoding="utf-8")
    before = handoff.read_report(state.sha)
    assert handoff.main(["recover", "--sha", sha]) == 2
    if problem == "unsupported":
        assert "installed Codex does not support cloud resume" in capsys.readouterr().err
    assert not calls.exists()
    assert handoff.read_report(state.sha) == before


@pytest.mark.parametrize("failure", ["active", "unavailable", "other-thread", "no-final"])
def test_resume_never_republishes_or_clears_uncertain_outcome(interrupted, failure, capsys):
    _, calls, state, oid, gh, _ = interrupted
    codex = gh.with_name("codex")
    body = {
        "active": "echo 'remote thread already has an active turn' >&2\nexit 1",
        "unavailable": "echo 'workspace unavailable' >&2\nexit 1",
        "other-thread": STARTED.replace(THREAD, THREAD[:-1] + "0") + "\n" + COMPLETED,
        "no-final": STARTED + "\n" + COMPLETED,
    }[failure]
    codex.write_text(codex.read_text(encoding="utf-8").replace(f"{STARTED}\nexit 1", body), encoding="utf-8")
    assert handoff.main(["recover", "--sha", state.sha]) == 2
    args = calls.read_text(encoding="utf-8").splitlines()
    assert args[:5] == ["exec", "resume", "--cloud", "--json", THREAD]
    assert "PR #123" in args[5] and state.attempt in args[5]
    assert handoff.read_report(state.sha)[0] == oid
    calls.unlink()
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not calls.exists()
    assert ENVIRONMENT not in capsys.readouterr().err


@pytest.mark.parametrize("lost_session", [False, True])
def test_recovery_verifies_existing_pr_then_consumes_the_matching_report(interrupted, lost_session):
    repo, calls, state, oid, gh, pull = interrupted
    if lost_session:
        state = replace(state, session="", phase="publication", done=True)
        oid = handoff.push_report(state.sha, state.message(), oid)
    codex = gh.with_name("codex")
    final = replace(state, phase="publication", done=True).message("success: PR #123 opened")
    commit = _git(repo, "commit-tree", _git(repo, "rev-parse", "HEAD^{tree}"), "-m", final)
    ref = handoff.REPORT_REF.format(sha=state.sha)
    command = f"git push --quiet --force-with-lease={ref}:{oid} origin {commit}:{ref} || exit 1"
    codex.write_text(
        codex.read_text(encoding="utf-8").replace(f"{STARTED}\nexit 1", f"{STARTED}\n{command}\n{COMPLETED}"),
        encoding="utf-8",
    )
    gh.write_text(
        f"#!/bin/sh\nif [ \"$2\" = view ]; then echo '{json.dumps(pull)}'; else echo '{json.dumps([pull])}'; fi\n"
    )
    assert handoff.main(["recover", "--sha", state.sha]) == 0
    assert calls.read_text(encoding="utf-8").splitlines()[4] == THREAD
    assert handoff.read_report(state.sha) is None
    assert _git(repo, "ls-remote", "origin", f"refs/heads/{state.branch}").split()[0] == state.sha


@pytest.mark.parametrize("outcome", ["matching", "different-attempt", "different-thread"])
def test_completion_after_lost_workspace_push(tmp_path, monkeypatch, outcome):
    _codex_repo(tmp_path, monkeypatch)
    _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{COMPLETED}")
    state = handoff._initial("codex", SHA, "fix/example")
    final = replace(state, phase="publication", done=True)
    if outcome == "different-attempt":
        final = replace(final, attempt="a" * 32)
    elif outcome == "different-thread":
        final = replace(final, session=f"Codex {THREAD[:-1]}0")

    def reserve_only(sha, message, previous=""):
        if previous:
            raise handoff.HandoffError("network unavailable")
        return SHA

    monkeypatch.setattr(handoff, "push_report", reserve_only)
    monkeypatch.setattr(handoff, "_poll_report", lambda *args: ("oid", final.message("success: PR #123 opened")))
    if outcome == "matching":
        handoff.run_codex(handoff.codex_command("publish"), SHA, state=state)
        assert THREAD in handoff._binding_path(SHA).read_text(encoding="utf-8")
    else:
        with pytest.raises(handoff.HandoffError, match="unconfirmed success"):
            handoff.run_codex(handoff.codex_command("publish"), SHA, state=state)


@pytest.mark.parametrize("override", ["ACCOUNT_KIND", "OPENAI_API_KEY", "CODEX_API_KEY", "INCLUDED_CREDITS"])
def test_codex_refuses_paid_or_unverified_usage_before_push(tmp_path, monkeypatch, capsys, override):
    repo, _ = _codex_repo(tmp_path, monkeypatch)
    calls = _codex_stub(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setenv(override, "true" if override == "INCLUDED_CREDITS" else "private-override")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not _git(repo, "ls-remote", "origin")
    assert not calls.exists()
    assert "private-override" not in capsys.readouterr().err


def test_auto_selects_codex_once_and_preserves_uncertain_outcome(tmp_path, monkeypatch, capsys):
    repo, sha = _codex_repo(tmp_path, monkeypatch)
    calls = _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{FAILED}")
    monkeypatch.setattr(handoff, "_usage_json", lambda *args: {"loggedIn": True, "authMethod": "claude.ai"})
    monkeypatch.setattr(handoff, "create_session", lambda *args: pytest.fail("unexpected Claude launch"))
    assert handoff.main(["start", "--provider", "auto", "--dry-run"]) == 0
    assert not calls.exists() and not _git(repo, "ls-remote", "origin")
    assert "selected codex" in capsys.readouterr().err
    assert handoff.main(["start", "--provider", "auto"]) == 2
    assert calls.read_text(encoding="utf-8").splitlines()[:2] == ["exec", "--cloud"]
    pending = handoff.read_report(sha)
    assert THREAD in pending[1]
    calls.unlink()
    assert handoff.main(["start", "--provider", "auto"]) == 2
    assert not calls.exists() and handoff.read_report(sha) == pending


def test_credit_change_blocks_recovery_without_clearing_progress(interrupted, monkeypatch):
    _, calls, state, oid, _, _ = interrupted
    monkeypatch.setenv("INCLUDED_CREDITS", "true")
    assert handoff.main(["recover", "--sha", state.sha]) == 2
    assert not calls.exists()
    assert handoff.read_report(state.sha)[0] == oid


def test_codex_rejects_api_login_before_push(tmp_path, monkeypatch, capsys):
    repo, _ = _codex_repo(tmp_path, monkeypatch)
    _codex_stub(tmp_path, monkeypatch, "exit 1")
    (tmp_path / "codex-bin" / "codex").write_text("#!/bin/sh\necho 'API key private-value' >&2\n", encoding="utf-8")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not _git(repo, "ls-remote", "origin")
    error = capsys.readouterr().err
    assert "private-value" not in error
    assert '"retry_safe": true' in error
