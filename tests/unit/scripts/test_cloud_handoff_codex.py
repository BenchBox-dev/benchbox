from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from tests.unit.scripts.test_cloud_handoff import SHA, _git, _with_bare_origin, handoff

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform == "win32", reason="The Codex stub is a POSIX executable"),
]

THREAD = "6b32678b-f770-83e9-8b87-982a3725018b"
STARTED = "echo '" + json.dumps({"type": "thread.started", "thread_id": THREAD}) + "'"
COMPLETED = 'echo \'{"type":"turn.completed"}\''
FAILED = 'echo \'{"type":"turn.failed"}\''


def _codex_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    bin_dir = tmp_path / "codex-bin"
    bin_dir.mkdir()
    calls = tmp_path / "codex-args"
    monkeypatch.setenv(handoff.CODEX_ENV, "configured-env")
    stub = bin_dir / "codex"
    stub.write_text(
        '#!/bin/sh\nif [ "$1" = login ]; then echo "Logged in using ChatGPT" >&2; exit 0; fi\n'
        'if [ "$2" = --help ]; then echo "--cloud --json --env"; exit 0; fi\n'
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
    calls = _codex_stub(tmp_path, monkeypatch, f"echo not-json\n{STARTED}\n{COMPLETED}")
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
    assert args[:7] == ["exec", "--cloud", "--json", "--env", "configured-env", "--model", "gpt-x"]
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
    with pytest.raises(handoff.HandoffError, match=f"{THREAD} ended.*-minute limit.*ACTION=wait SHA={SHA}"):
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
def test_stream_completion_needs_matching_success(tmp_path, monkeypatch, result):
    _codex_stub(tmp_path, monkeypatch, f"{STARTED}\n{COMPLETED}")
    state = handoff._initial("codex", SHA, "fix/example")
    report = None if result == "missing" else ("oid", state.message(f"{result}: PR #123 opened"))
    monkeypatch.setattr(handoff, "push_report", lambda *args: SHA)
    monkeypatch.setattr(handoff, "_poll_report", lambda *args: report)
    if result == "success":
        handoff.run_codex(handoff.codex_command("publish"), SHA, state=state)
    else:
        with pytest.raises(handoff.HandoffError, match=result):
            handoff.run_codex(handoff.codex_command("publish"), SHA, state=state)


def test_codex_rejects_api_login_before_push(tmp_path, monkeypatch, capsys):
    repo, _ = _codex_repo(tmp_path, monkeypatch)
    _codex_stub(tmp_path, monkeypatch, "exit 1")
    (tmp_path / "codex-bin" / "codex").write_text("#!/bin/sh\necho 'API key private-value' >&2\n", encoding="utf-8")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not _git(repo, "ls-remote", "origin")
    error = capsys.readouterr().err
    assert "private-value" not in error
    assert '"retry_safe": true' in error
