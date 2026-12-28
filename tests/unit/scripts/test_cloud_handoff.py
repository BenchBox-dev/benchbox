from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
SHA = "c1a0b00f771169df8e47aff4148d5ebccd21c356"
CODEX_THREAD = "6b32678b-f770-83e9-8b87-982a3725018b"
CODEX_STARTED = "echo '" + json.dumps({"type": "thread.started", "thread_id": CODEX_THREAD}) + "'"
CODEX_COMPLETED = 'echo \'{"type":"turn.completed"}\''
CODEX_FAILED = 'echo \'{"type":"turn.failed"}\''
CLI_OUTPUT = (
    "\x1b[2K\x1b[1GCreated cloud session: Publish ci/fast-gate-own-tests to BenchBox\r\n"
    "View: https://claude.ai/code/session_01XSrqkCAFBrxRgXfAsDYfeZ?from=cli&m=0\r\n"
    "Resume with: claude --teleport session_01XSrqkCAFBrxRgXfAsDYfeZ\r\n"
)
TRUST_SCREEN = (
    "\x1b[1CQuick\x1b[1Csafety\x1b[1Ccheck\r\n\x1b[2C\u276fNo,\x1b[1Cexit\r\n"
    "\x1b[4CYes,\x1b[1CI\x1b[1Ctrust\x1b[1Cthis\x1b[1Cfolder\r\n"
)


def _load():
    spec = importlib.util.spec_from_file_location("cloud_handoff", ROOT / "scripts" / "cloud_handoff.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


handoff = _load()


def test_session_id_is_read_from_cli_output_with_terminal_codes() -> None:
    assert handoff.session_id(CLI_OUTPUT) == "session_01XSrqkCAFBrxRgXfAsDYfeZ"


def test_session_id_waits_until_the_id_is_complete() -> None:
    assert handoff.session_id("Resume with: claude --teleport session_01XSrqk") is None


def test_trust_prompt_is_detected_when_spaces_are_cursor_moves() -> None:
    assert handoff.trust_prompt_shown(TRUST_SCREEN)
    assert not handoff.trust_prompt_shown(CLI_OUTPUT)


@pytest.mark.parametrize(
    ("branch", "porcelain", "reason"),
    [
        ("", "", "detached"),
        ("develop", "", "protected"),
        ("release/0.5.x", "", "protected"),
        ("feat/tpcdi-reopen--tpcdi-metric", "", "batch member"),
        ("ci/fast-gate-own-tests", "?? notes.txt", "uncommitted"),
    ],
)
def test_unpublishable_branches_are_refused(branch: str, porcelain: str, reason: str) -> None:
    with pytest.raises(handoff.HandoffError, match=reason):
        handoff.check_publishable(branch, porcelain)


def test_feature_branch_with_clean_tree_is_publishable() -> None:
    handoff.check_publishable("ci/fast-gate-own-tests", "")


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("pending: preflight running", ("pending", "preflight running")),
        ("success: PR #4600 opened\n\nHEAD abc", ("success", "PR #4600 opened")),
        ("failure: preflight: 1 test failed", ("failure", "preflight: 1 test failed")),
        ("done, see above", ("error", "unreadable report: 'done, see above'")),
        ("", ("error", "unreadable report: ''")),
    ],
)
def test_report_first_line_gives_state_and_description(message: str, expected: tuple[str, str]) -> None:
    assert handoff.parse_report(message) == expected


@pytest.mark.parametrize(("state", "code"), [("pending", None), ("success", 0), ("failure", 1), ("error", 1)])
def test_only_final_states_end_the_wait(state: str, code: int | None) -> None:
    assert handoff.final_exit(state) == code


def test_prompt_names_the_exact_commit_and_report_branch() -> None:
    prompt = handoff.render_prompt("BenchBox-dev/benchbox", "ci/fast-gate-own-tests", SHA)
    assert f"refs/heads/cloud-handoff/{SHA}" in prompt
    assert "git checkout -B ci/fast-gate-own-tests origin/ci/fast-gate-own-tests" in prompt
    assert '"$(git commit-tree "$(git hash-object -t tree --stdin </dev/null)"' in prompt
    assert not any(name in prompt for name in ("$repo", "$branch", "$sha"))


def test_prompt_opens_the_pull_request_with_the_variables_pr_open_reads() -> None:
    prompt = handoff.render_prompt("BenchBox-dev/benchbox", "ci/fast-gate-own-tests", SHA)
    assert 'make pr-open TITLE="<title>" PR_BODY_FILE=/tmp/cloud-handoff-pr-body.md' in prompt
    assert "gh api repos/BenchBox-dev/benchbox/pulls/<number> --jq .body" in prompt
    assert "failure: PR body does not match the written body file" in prompt
    assert "BODY_FILE=" not in prompt.replace("PR_BODY_FILE=", "")


def test_cloud_command_puts_session_flags_after_the_prompt() -> None:
    assert handoff.cloud_command("publish", "sonnet", "low") == [
        "claude",
        "--cloud",
        "publish",
        "--model",
        "sonnet",
        "--effort",
        "low",
    ]
    assert handoff.cloud_command("publish") == ["claude", "--cloud", "publish"]


def test_codex_prompt_requires_review_credentials_for_new_prs() -> None:
    codex = handoff.render_prompt("BenchBox-dev/benchbox", "fix/example", SHA, "codex")
    claude = handoff.render_prompt("BenchBox-dev/benchbox", "fix/example", SHA)
    for target in ("pr-preflight", "pr-open"):
        assert f"BENCHBOX_EPHEMERAL_CLONE=1 BENCHBOX_HEAVY_MIN_FREE_DISK_GIB=5 make {target}" in codex
        assert f"Run make {target}" in claude
    assert 'BENCHBOX_GIT_EMAIL="$(git log -1 --format=%ae)" make cloud-bootstrap if its marker is absent' in codex
    assert "3. Run make cloud-bootstrap if its marker is absent" in claude
    assert "The gateway must be reachable" in claude
    assert "The gateway must be reachable" not in codex
    assert "Confirm privately that origin is the GitHub repository BenchBox-dev/benchbox." in codex
    assert "A new pull request needs a reachable gateway, pinned omp and a classifier key." in codex
    assert f"printf '%s  %s\\n' {handoff.CODEX_GH_SHA256}" in codex
    assert "$CLAUDE_CODE_SESSION_ID" in claude
    assert "CLAUDE_CODE_SESSION_ID" not in codex
    assert f"refs/heads/cloud-handoff/{SHA}" in codex


def _codex_stub(tmp_path: Path, monkeypatch, body: str) -> Path:
    if sys.platform == "win32":
        pytest.skip("The stub is a POSIX executable")
    bin_dir = tmp_path / "codex-bin"
    bin_dir.mkdir()
    calls = tmp_path / "codex-args"
    stub = bin_dir / "codex"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{calls}"\n{body}\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return calls


def _codex_repo(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")
    monkeypatch.setattr(handoff, "refuse_fork_branch", lambda *args: None)
    return repo, _git(repo, "rev-parse", "HEAD").strip()


def test_codex_start_pushes_the_branch_and_links_the_session(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, sha = _codex_repo(tmp_path, monkeypatch)
    monkeypatch.setenv("BENCHBOX_CODEX_ENV", "configured-env")
    calls = _codex_stub(tmp_path, monkeypatch, f"echo not-json\n{CODEX_STARTED}\n{CODEX_COMPLETED}")
    assert handoff.main(["start", "--provider", "codex", "--model", "gpt-x"]) == 0
    args = calls.read_text(encoding="utf-8").splitlines()
    assert args[:7] == ["exec", "--cloud", "--json", "--env", "configured-env", "--model", "gpt-x"]
    branch = _git(repo, "branch", "--show-current").strip()
    assert _git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0] == sha
    report = handoff.read_report(sha)
    assert report is not None
    assert report[1].startswith("pending: ")
    assert CODEX_THREAD in report[1]
    assert f"ACTION=wait SHA={sha}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "body",
    [
        CODEX_STARTED,
        f"{CODEX_STARTED}\n{CODEX_FAILED}\n{CODEX_COMPLETED}",
        f"{CODEX_STARTED}\n{CODEX_COMPLETED}\nexit 1",
        f"{CODEX_STARTED}\n{CODEX_STARTED}\n{CODEX_COMPLETED}",
        'echo \'{"type":"thread.started","thread_id":"invalid-id"}\'\necho \'{"type":"turn.completed"}\'',
    ],
)
def test_codex_start_fails_when_the_turn_does_not_complete(tmp_path: Path, monkeypatch, capsys, body: str) -> None:
    _, sha = _codex_repo(tmp_path, monkeypatch)
    _codex_stub(tmp_path, monkeypatch, body)
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert f"ACTION=wait SHA={sha} before starting another" in capsys.readouterr().err


def test_codex_start_shows_the_cli_error_without_secrets_when_no_session_starts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _, sha = _codex_repo(tmp_path, monkeypatch)
    token = "ghp_" + "a1B2" * 9
    calls = _codex_stub(tmp_path, monkeypatch, f"echo 'Error: not signed in {token}' >&2\nexit 1")
    assert handoff.main(["start", "--provider", "codex"]) == 2
    error = capsys.readouterr().err
    assert "no session ID received" in error
    assert "Error: not signed in" in error
    assert token not in error
    assert handoff.read_report(sha)[1] == "pending: starting Codex cloud session"
    calls.unlink()
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert not calls.exists()


def test_codex_start_refuses_an_effort_before_pushing(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, _ = _codex_repo(tmp_path, monkeypatch)
    calls = _codex_stub(tmp_path, monkeypatch, "exit 0")
    before = _git(repo, "ls-remote", "origin")
    assert handoff.main(["start", "--provider", "codex", "--effort", "medium"]) == 2
    assert "omit EFFORT" in capsys.readouterr().err
    assert _git(repo, "ls-remote", "origin") == before
    assert not calls.exists()


def test_start_refuses_an_unknown_effort() -> None:
    with pytest.raises(SystemExit):
        handoff.main(["start", "--effort", "extreme"])


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.strip()


def _repo(tmp_path: Path, origin: str = "https://github.com/acme/widgets.git") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch", "fix/example")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "init")
    _git(repo, "remote", "add", "origin", origin)
    return repo


def _with_bare_origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--quiet", "--bare", str(origin))
    return _repo(tmp_path, str(origin))


@pytest.mark.parametrize("state", ["pending", "success", "error", "failure"])
def test_restart_refuses_an_existing_report_and_names_the_wait_command(tmp_path, monkeypatch, capsys, state):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")
    monkeypatch.setattr(handoff, "open_fork_pulls", lambda repo: [])
    monkeypatch.setattr(handoff, "create_session", lambda *args: pytest.fail("duplicate session"))
    head = _git(repo, "rev-parse", "HEAD")
    handoff.push_report(head, f"{state}: previous session")
    before = handoff.read_report(head)
    assert handoff.main(["start"]) == 2
    assert f"make cloud-handoff ACTION=wait SHA={head}" in capsys.readouterr().err
    assert handoff.read_report(head) == before


def test_immediate_final_survives_late_pending_and_failed_retry_push(tmp_path, monkeypatch, capsys):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")
    monkeypatch.setattr(handoff, "open_fork_pulls", lambda repo: [])
    monkeypatch.setattr(handoff, "prepare_clone", lambda *args: repo)
    head = _git(repo, "rev-parse", "HEAD")
    handoff.push_report(head, "error: earlier session")
    assert handoff.wait(head, 1, 0) == 1
    capsys.readouterr()

    def complete(*args):
        handoff.push_report(head, "failure: immediate result")
        return "session_01AB"

    monkeypatch.setattr(handoff, "create_session", complete)
    assert handoff.main(["start"]) == 2
    assert "do not start another one" in capsys.readouterr().err
    assert handoff.wait(head, 1, 0) == 1
    out = capsys.readouterr().out
    assert "immediate result" in out and "earlier session" not in out


def test_wait_does_not_delete_a_successor_or_lose_success(tmp_path, monkeypatch, capsys):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    handoff.push_report(SHA, "success: PR #12 opened")
    ref = handoff.REPORT_REF.format(sha=SHA)

    def replace(*args):
        _git(repo, "push", "origin", "--delete", ref)
        handoff.push_report(SHA, "pending: next session")

    monkeypatch.setattr(handoff, "opened_pr_problem", replace)
    assert handoff.wait(SHA, 1, 0) == 0
    captured = capsys.readouterr()
    assert "PR #12 opened" in captured.out and "warning: could not remove" in captured.err
    assert handoff.read_report(SHA)[1] == "pending: next session"


@pytest.fixture
def wait_clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def advance(seconds):
        clock.now += seconds

    monkeypatch.setattr(handoff, "monotonic", lambda: clock.now)
    monkeypatch.setattr(handoff, "sleep", advance)
    return clock


def test_missing_report_wait_announces_sha_and_stops_at_grace(monkeypatch, capsys, wait_clock):
    def missing(sha):
        if wait_clock.now == 0:
            assert sha in capsys.readouterr().out

    monkeypatch.setattr(handoff, "read_report", missing)
    assert handoff.wait(SHA, 90, 200) == 3
    assert wait_clock.now == 300
    out = capsys.readouterr().out
    assert SHA in out and "wrong commit" in out and "already consumed" in out


def test_remote_failure_does_not_count_as_absence(tmp_path, monkeypatch, capsys, wait_clock):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    handoff.push_report(SHA, "failure: eventually visible")
    read = handoff.read_report
    events = iter([None, handoff.HandoffError("network down"), None, read(SHA)])

    def poll(sha):
        event = next(events)
        if isinstance(event, Exception):
            raise event
        return event

    monkeypatch.setattr(handoff, "read_report", poll)
    assert handoff.wait(SHA, 90, 200) == 1
    captured = capsys.readouterr()
    assert "network down" in captured.err and "eventually visible" in captured.out


def test_wait_bounds_git_and_does_not_guess_the_branch_is_missing(monkeypatch, capsys):
    def slow_remote(sha):
        handoff._run([sys.executable, "-c", "import time; time.sleep(5)"])

    monkeypatch.setattr(handoff, "read_report", slow_remote)
    assert handoff.wait(SHA, 0.001, 60) == 3
    captured = capsys.readouterr()
    assert "exceeded the wait deadline" in captured.err
    assert "wrong commit" not in captured.out


def test_hung_read_leaves_time_to_recover_a_final_report(tmp_path, monkeypatch, capsys, wait_clock):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    handoff.push_report(SHA, "failure: recovered result")
    read = handoff.read_report

    def hang_once(sha):
        monkeypatch.setattr(handoff, "read_report", read)
        wait_clock.now += 46
        return read(sha)

    monkeypatch.setattr(handoff, "read_report", hang_once)
    assert handoff.wait(SHA, 1, 60) == 1
    captured = capsys.readouterr()
    assert "wait deadline reached" in captured.err and "recovered result" in captured.out


def test_report_in_last_interval_still_gets_pr_validation_and_cleanup(tmp_path, monkeypatch, wait_clock):
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    head_branch = _git(repo, "branch", "--show-current")
    read = handoff.read_report
    polls = []

    def report(sha):
        polls.append(wait_clock.now)
        if len(polls) == 1:
            return None
        handoff.push_report(sha, "success: PR #12 opened")
        wait_clock.now += 3
        result = read(sha)
        wait_clock.now = 61
        return result

    monkeypatch.setattr(handoff, "read_report", report)
    monkeypatch.setattr(handoff, "pr_text", lambda number: ("fix: late result", "", SHA, head_branch))
    assert handoff.wait(SHA, 1, 60) == 0
    assert len(polls) == 2 and 0 < polls[-1] < 60
    assert read(SHA) is None


def test_wait_returns_the_final_report_and_removes_its_branch(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    handoff.push_report(SHA, "failure: preflight: 1 test failed\n\nFAILED tests/unit/test_x.py::test_y")

    code = handoff.wait(SHA, timeout_minutes=1, interval_seconds=0)

    assert code == 1
    out = capsys.readouterr().out
    assert "cloud-handoff: failure: preflight: 1 test failed" in out
    assert "FAILED tests/unit/test_x.py::test_y" in out
    assert _git(repo, "ls-remote", "origin", f"refs/heads/cloud-handoff/{SHA}") == ""


def test_wait_reports_a_stall_with_the_session_link(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    handoff.push_report(SHA, "pending: cloud session started\n\nSession: https://claude.ai/code/session_01AB")

    code = handoff.wait(SHA, timeout_minutes=0, interval_seconds=0)

    assert code == handoff.STALLED_EXIT
    out = capsys.readouterr().out
    assert "stalled" in out and "https://claude.ai/code/session_01AB" in out


@pytest.mark.parametrize(
    ("body", "error", "code", "shown"),
    [
        ("Adds a grace period.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_", None, 0, "it is exempt"),
        (
            "Adds a grace period.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_\n\nMore.",
            None,
            1,
            "_Generated by",
        ),
        (
            "Adds a grace period.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)",
            None,
            1,
            "Generated with",
        ),
        ("Adds a grace period.\n\nVerified with make pr-preflight.", None, 0, None),
        ("", "unavailable", 1, "cannot read PR #4687"),
        ("", "bad-json", 1, "cannot read PR #4687"),
    ],
)
def test_wait_checks_the_opened_pr_text_after_success(
    tmp_path: Path, monkeypatch, capsys, body: str, error: str | None, code: int, shown: str | None
) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    branch = _git(repo, "branch", "--show-current")
    run = handoff._run

    def run_with_pr(cmd, cwd=None, stdin=None):
        if cmd == ["git", "remote", "get-url", "origin"]:
            return "https://github.com/acme/widgets.git"
        if cmd[:3] != ["gh", "pr", "view"]:
            return run(cmd, cwd=cwd, stdin=stdin)
        if error == "unavailable":
            raise handoff.HandoffError("GitHub could not read the pull request")
        if error == "bad-json":
            return "not JSON"
        pull = {"title": "fix: grace", "body": body, "headRefOid": SHA, "headRefName": branch}
        return json.dumps({field: pull[field] for field in cmd[cmd.index("--json") + 1].split(",")})

    monkeypatch.setattr(handoff, "_run", run_with_pr)
    handoff.push_report(SHA, "success: PR #4687 opened\n\nHEAD: x")

    assert handoff.wait(SHA, timeout_minutes=1, interval_seconds=0) == code

    if shown is not None:
        assert shown in capsys.readouterr().out
    assert _git(repo, "ls-remote", "origin", f"refs/heads/cloud-handoff/{SHA}") == ""


@pytest.mark.parametrize(
    ("head", "branch", "shown"),
    [
        ("f" * 40, None, "at ffffffffffff, not the handed-off"),
        (SHA, "fix/other", "PR #12 is fix/other at"),
    ],
)
def test_wait_fails_a_success_naming_another_branch_or_head(
    tmp_path: Path, monkeypatch, capsys, head: str, branch: str | None, shown: str
) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    reported = branch or _git(repo, "branch", "--show-current")
    monkeypatch.setattr(handoff, "pr_text", lambda number: ("fix: other", "Clean body.", head, reported))
    handoff.push_report(SHA, "success: PR #12 opened")

    assert handoff.wait(SHA, timeout_minutes=1, interval_seconds=0) == 1
    assert shown in capsys.readouterr().out


def test_wait_fails_a_success_it_cannot_check(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    handoff.push_report(SHA, "success: pull request opened")

    assert handoff.wait(SHA, timeout_minutes=1, interval_seconds=0) == 1
    assert "names no PR number" in capsys.readouterr().out


def test_start_leaves_the_branch_tracking_its_pushed_remote_branch(tmp_path: Path, monkeypatch) -> None:
    repo = _with_bare_origin(tmp_path)
    _git(repo, "push", "--quiet", "origin", "HEAD:refs/heads/develop")
    _git(repo, "fetch", "--quiet", "origin")
    _git(repo, "branch", "--quiet", "--set-upstream-to=origin/develop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")
    monkeypatch.setattr(handoff, "open_fork_pulls", lambda repo_slug: [])
    monkeypatch.setattr(handoff, "prepare_clone", lambda repo_slug, branch, sha, root: tmp_path)
    monkeypatch.setattr(handoff, "create_session", lambda command, cwd: "session_01AB")
    monkeypatch.setattr(handoff, "push_report", lambda sha, message: None)

    assert handoff.start(dry_run=False) == 0

    assert _git(repo, "rev-parse", "--abbrev-ref", "@{u}") == "origin/fix/example"
    assert _git(repo, "status", "-sb").splitlines()[0] == "## fix/example...origin/fix/example"


def _published_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = _with_bare_origin(tmp_path)
    _git(repo, "push", "--quiet", "origin", "HEAD:refs/heads/fix/example")
    return repo, _git(repo, "rev-parse", "HEAD")


def _remote_head(repo: Path) -> str:
    return _git(repo, "ls-remote", "origin", "refs/heads/fix/example").split()[0]


def test_push_branch_fast_forwards_without_a_lease(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, _ = _published_repo(tmp_path)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "next")
    new = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    commands: list[list[str]] = []
    run = handoff._run
    monkeypatch.setattr(handoff, "_run", lambda cmd, *a, **k: commands.append(list(cmd)) or run(cmd, *a, **k))

    handoff.push_branch("fix/example", new)

    assert _remote_head(repo) == new
    assert not any(arg.startswith("--force") for cmd in commands for arg in cmd)
    assert "rewrote" not in capsys.readouterr().out


def test_push_branch_rewrites_a_rebased_branch_under_a_lease(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, old = _published_repo(tmp_path)
    _git(repo, "commit", "--quiet", "--amend", "--allow-empty", "-m", "rebased")
    new = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    commands: list[list[str]] = []
    run = handoff._run
    monkeypatch.setattr(handoff, "_run", lambda cmd, *a, **k: commands.append(list(cmd)) or run(cmd, *a, **k))

    handoff.push_branch("fix/example", new)

    assert _remote_head(repo) == new
    assert f"--force-with-lease=refs/heads/fix/example:{old}" in sum(commands, [])
    assert "--force" not in sum(commands, [])
    out = capsys.readouterr().out
    assert "rewrote fix/example" in out and old in out and new in out


def test_push_branch_fetches_an_unseen_remote_head_before_classifying_it(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, _ = _published_repo(tmp_path)
    other = tmp_path / "other"
    _git(tmp_path, "clone", "--quiet", "--branch", "fix/example", str(tmp_path / "origin.git"), str(other))
    _git(other, "commit", "--quiet", "--allow-empty", "-m", "elsewhere")
    _git(other, "push", "--quiet", "origin", "HEAD:refs/heads/fix/example")
    unseen = _remote_head(repo)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "mine")
    new = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)

    handoff.push_branch("fix/example", new)

    assert _git(repo, "cat-file", "-t", unseen) == "commit"
    assert f"from {unseen} to {new}" in capsys.readouterr().out


def test_push_branch_refuses_when_the_remote_head_cannot_be_compared(tmp_path: Path, monkeypatch) -> None:
    repo, _ = _published_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "remote_head", lambda ref: "1" * 40)

    with pytest.raises(handoff.HandoffError):
        handoff.push_branch("fix/example", _git(repo, "rev-parse", "HEAD"))

    assert _remote_head(repo) != "1" * 40


def test_push_branch_refuses_when_the_remote_moved_after_it_was_read(tmp_path: Path, monkeypatch) -> None:
    repo, old = _published_repo(tmp_path)
    other = tmp_path / "other"
    _git(tmp_path, "clone", "--quiet", "--branch", "fix/example", str(tmp_path / "origin.git"), str(other))
    _git(other, "commit", "--quiet", "--allow-empty", "-m", "elsewhere")
    _git(other, "push", "--quiet", "origin", "HEAD:refs/heads/fix/example")
    moved = _remote_head(repo)
    _git(repo, "commit", "--quiet", "--amend", "--allow-empty", "-m", "rebased")
    new = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "remote_head", lambda ref: old)

    with pytest.raises(handoff.HandoffError, match="refs/heads/fix/example"):
        handoff.push_branch("fix/example", new)

    assert _remote_head(repo) == moved


@pytest.mark.parametrize("failing_step", ["push_branch", "prepare_clone"])
def test_start_stops_before_any_session_when_an_earlier_step_fails(
    failing_step: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")
    monkeypatch.setattr(handoff, "open_fork_pulls", lambda repo_slug: [])

    def refuse(*args) -> None:
        raise handoff.HandoffError("git push failed: stale info")

    def no_session(*args, **kwargs):
        raise AssertionError("a session must not start")

    monkeypatch.setattr(handoff, failing_step, refuse)
    monkeypatch.setattr(handoff, "create_session", no_session)

    assert handoff.main(["start"]) == 2
    captured = capsys.readouterr()
    assert "stale info" in captured.err
    assert "claude.ai/code" not in captured.out + captured.err


@pytest.mark.skipif(sys.platform == "win32", reason="Cloud sessions use a POSIX terminal")
@pytest.mark.parametrize(
    ("program", "state", "detail"),
    [
        ("print('private-output'); raise SystemExit(7)", "exited with status 7", "bytes received"),
        ("import time; time.sleep(30)", "still running", "0 bytes received"),
        ("input('private-prompt')", "still running", "14 bytes received"),
    ],
)
def test_no_session_id_redacts_output_and_reports_status(tmp_path, monkeypatch, program, state, detail):
    (tmp_path / "claude").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(handoff.HandoffError) as failure:
        handoff.create_session(["claude", "-c", program], tmp_path, timeout=2)
    message = str(failure.value)
    assert state in message and detail in message
    assert "A session may exist" in message and "https://claude.ai/code" in message
    assert "private-" not in message


def test_start_shows_the_running_session_when_its_report_push_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _with_bare_origin(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    url = "https://claude.ai/code/session_01AB"
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda remote_url: "acme/widgets")
    monkeypatch.setattr(handoff, "open_fork_pulls", lambda repo_slug: [])
    monkeypatch.setattr(handoff, "prepare_clone", lambda *args: tmp_path)
    sessions = []
    monkeypatch.setattr(handoff, "create_session", lambda *args: sessions.append(args) or "session_01AB")
    push_report = handoff.push_report

    def refuse(sha: str, message: str) -> None:
        raise handoff.HandoffError("git push --quiet failed: Operation timed out")

    monkeypatch.setattr(handoff, "push_report", refuse)

    assert handoff.main(["start"]) == 2
    captured = capsys.readouterr()
    assert url in captured.out
    assert f"make cloud-handoff ACTION=wait SHA={head}" in captured.out
    assert url in captured.err
    assert "do not start another one" in captured.err
    assert "Operation timed out" in captured.err
    assert len(sessions) == 1

    push_report(head, "failure: preflight: 1 test failed")
    assert handoff.wait(head, timeout_minutes=1, interval_seconds=0) == 1
    assert "failure: preflight: 1 test failed" in capsys.readouterr().out


def _start_in(repo: Path, monkeypatch, pulls: list[dict] | None, *flags: str) -> int:
    run = handoff._run

    def run_with_pulls(cmd, *args, **kwargs):
        if cmd[0] != "gh":
            return run(cmd, *args, **kwargs)
        if pulls is None:
            raise handoff.HandoffError("gh pr list failed: HTTP 502")
        return json.dumps(pulls)

    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "_run", run_with_pulls)
    return handoff.main(["start", *flags])


def _pull(number: int, head: str, fork: bool) -> dict:
    return {"number": number, "headRefOid": head, "isCrossRepository": fork}


@pytest.fixture
def no_side_effects(monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("a refused hand-off must not push, start a session or report")

    for name in ("push_branch", "prepare_clone", "create_session", "push_report"):
        monkeypatch.setattr(handoff, name, forbidden)


@pytest.mark.parametrize("own_pull", [False, True])
def test_dry_run_prints_the_prompt_for_a_same_repository_branch(
    tmp_path: Path, monkeypatch, capsys, own_pull: bool
) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    pulls = [_pull(7, "1" * 40, fork=True), *([_pull(8, head, fork=False)] if own_pull else [])]

    assert _start_in(repo, monkeypatch, pulls, "--dry-run") == 0

    out = capsys.readouterr().out
    assert f"refs/heads/cloud-handoff/{head}" in out
    assert "branch fix/example of acme/widgets" in out


def test_dry_run_refuses_uncommitted_work(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _repo(tmp_path)
    (repo / "notes.txt").write_text("draft\n", encoding="utf-8")

    assert _start_in(repo, monkeypatch, [], "--dry-run") == 2
    assert "uncommitted or untracked files" in capsys.readouterr().err


@pytest.mark.usefixtures("no_side_effects")
@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
@pytest.mark.parametrize("commits_on_top", [0, 1])
def test_start_refuses_a_branch_containing_an_open_fork_pull_request(
    tmp_path: Path, monkeypatch, capsys, commits_on_top: int, flags: tuple[str, ...]
) -> None:
    repo = _repo(tmp_path)
    fork_head = _git(repo, "rev-parse", "HEAD")
    for _ in range(commits_on_top):
        _git(repo, "commit", "--quiet", "--allow-empty", "-m", "maintainer fix")

    assert _start_in(repo, monkeypatch, [_pull(5046, fork_head, fork=True)], *flags) == 2

    err = capsys.readouterr().err
    assert "fork pull request #5046" in err
    assert "make pr-preflight" in err


@pytest.mark.usefixtures("no_side_effects")
@pytest.mark.parametrize(
    "config",
    [
        {"remote": "https://github.com/contributor/widgets.git", "merge": "refs/heads/fix/example"},
        {"remote": "contributor", "merge": "refs/heads/fix/example"},
        {"remote": "origin", "merge": "refs/heads/fix/example", "pushRemote": "contributor"},
        {"remote": "origin", "merge": "refs/pull/5046/head"},
    ],
)
@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_start_refuses_a_branch_that_tracks_a_fork(
    tmp_path: Path, monkeypatch, capsys, config: dict[str, str], flags: tuple[str, ...]
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "contributor", "git@github.com:contributor/widgets.git")
    for key, value in config.items():
        _git(repo, "config", f"branch.fix/example.{key}", value)

    assert _start_in(repo, monkeypatch, [], *flags) == 2
    assert "tracks a branch outside acme/widgets" in capsys.readouterr().err


def test_a_second_remote_for_the_same_repository_is_not_a_fork(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "config", "branch.fix/example.remote", "git@github.com:Acme/Widgets.git")

    assert _start_in(repo, monkeypatch, [], "--dry-run") == 0


@pytest.mark.usefixtures("no_side_effects")
@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_start_refuses_when_open_pull_requests_cannot_be_listed(
    tmp_path: Path, monkeypatch, capsys, flags: tuple[str, ...]
) -> None:
    assert _start_in(_repo(tmp_path), monkeypatch, None, *flags) == 2
    assert "HTTP 502" in capsys.readouterr().err


REVIEW_OUTPUT = (
    "Local review: reviewer omp, decision DO NOT SHIP.\n"
    "Summary text with [High] mentions.\n"
    "  [Critical] C1-F1 benchbox/core/a.py:12 Unbounded read of input\n"
    "      The body quotes TOKEN=abcd1234 and https://gw.example.ts.net/v1 and says more.\n"
    "  [High] C1-F2 scripts/b.py:7 Lock leaked on error path\n"
    "      Body detail two.\n"
    "  [Medium] tests/c.py:3 Missing assertion\n"
    "      Body detail three.\n"
    "Refusing to open the PR: the local review decided DO NOT SHIP.\n"
)


def test_findings_report_has_one_line_per_finding_without_bodies() -> None:
    lines = handoff.review_finding_lines(REVIEW_OUTPUT)
    assert lines == [
        "note: Local review: reviewer omp, decision DO NOT SHIP.",
        "C1-F1 Critical benchbox/core/a.py:12 Unbounded read of input",
        "C1-F2 High scripts/b.py:7 Lock leaked on error path",
        "- Medium tests/c.py:3 Missing assertion",
        "note: Refusing to open the PR: the local review decided DO NOT SHIP.",
    ]


def test_findings_report_redacts_secret_shaped_titles() -> None:
    output = (
        "  [High] C1-F1 a.py:1 Leaks token=sk-live-123 to https://gw.internal.ts.net/x via 100.64.0.5\n"
        f"  [High] C1-F2 a.py:2 Echoes {'A' * 40}\n"
    )
    report = "\n".join(handoff.review_finding_lines(output))
    for leaked in ("sk-live-123", "gw.internal", "100.64.0.5", "A" * 40):
        assert leaked not in report
    assert len(report.splitlines()) == 2


def test_findings_command_prints_only_finding_lines(tmp_path: Path, capsys) -> None:
    log = tmp_path / "pr-open.log"
    log.write_text(REVIEW_OUTPUT, encoding="utf-8")
    assert handoff.main(["findings", str(log)]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 5
    assert "body" not in "".join(printed).lower()


def test_findings_command_refuses_an_unreadable_log(tmp_path: Path, capsys) -> None:
    assert handoff.main(["findings", str(tmp_path / "missing.log")]) == 2


def test_prompt_reports_findings_through_the_extractor_not_the_log() -> None:
    prompt = handoff.render_prompt("BenchBox-dev/benchbox", "ci/fast-gate-own-tests", SHA)
    assert "scripts/cloud_handoff.py findings /tmp/cloud-handoff-pr-open.log" in prompt
    assert "> /tmp/cloud-handoff-pr-open.log 2>&1" in prompt


def test_findings_report_surfaces_the_verdict_and_medium_findings_of_a_zero_exit_review() -> None:
    output = (
        "Local review (advisory; it may differ from the CI review and posts nothing to GitHub): "
        "reviewer omp, decision SHIP WITH FIXES.\n"
        "  [Medium] C1-F1 scripts/a.py:4 Narrow the retry\n"
        "      Body.\n"
        "Local review: no Critical or High findings; pr-open may proceed.\n"
    )
    lines = handoff.review_finding_lines(output)
    assert lines[0].startswith("note: Local review (advisory")
    assert "decision SHIP WITH FIXES" in lines[0]
    assert "C1-F1 Medium scripts/a.py:4 Narrow the retry" in lines
    assert lines[-1] == "note: Local review: no Critical or High findings; pr-open may proceed."
    assert not any("Body" in line for line in lines)


def test_findings_report_surfaces_refusal_lines_redacted_and_bounded() -> None:
    output = (
        "Refusing to open PR: no gateway at https://gw.example.ts.net:4000/v1 (100.64.0.9).\n"
        f"Refusing to open PR: {'x' * 600}\n"
        "unrelated gh noise\n"
    )
    lines = handoff.review_finding_lines(output)
    assert len(lines) == 2
    assert "gw.example" not in lines[0] and "100.64.0.9" not in lines[0]
    assert all(len(line) <= len("note: ") + handoff.NOTE_LIMIT for line in lines)


@pytest.mark.parametrize(
    "leak",
    ["build-7.corp.example.com", "box.lan", "fd7a:115c:a1e0::1", "[2001:db8::1]", "host.local:8443", "10.1.2.3:4000"],
)
def test_findings_report_redacts_hosts_in_every_field(leak: str) -> None:
    output = f"  [High] {leak}-id {leak}:9 {leak}\n" if ":" not in leak else f"  [High] id-1 {leak}:9 {leak}\n"
    output += f"  [High] C1-F1 dir/{leak}:3 Title mentions {leak}\n"
    report = "\n".join(handoff.review_finding_lines(output))
    assert leak not in report
    assert len(report.splitlines()) == 2


def test_findings_report_keeps_ordinary_paths_and_ids() -> None:
    lines = handoff.review_finding_lines("  [Low] C2-F3 tests/unit/test_a.b.py:10 Plain title\n")
    assert lines == ["C2-F3 Low tests/unit/test_a.b.py:10 Plain title"]


def test_findings_report_keeps_a_long_path_intact() -> None:
    path = "tests/unit/scripts/test_cloud_handoff_report_review_findings_long_name.py"
    lines = handoff.review_finding_lines(f"  [Low] C1-F1 {path}:4 Plain title\n")
    assert lines == [f"C1-F1 Low {path[:120]}:4 Plain title"]
    assert "<redacted>" not in lines[0]


@pytest.mark.parametrize(
    "refusal",
    [
        "pr-open: the findings record file cannot be read: boom",
        "PR_BODY_FILE does not exist: /tmp/x.md",
        "REPO must be a GitHub owner/name identity",
        "origin remote is not a GitHub owner/name",
        "Could not resolve the origin remote",
        "Push failed for fix/x - aborting before opening a PR",
    ],
)
def test_findings_report_surfaces_pr_open_failure_lines(refusal: str) -> None:
    assert handoff.review_finding_lines(f"noise\n{refusal}\n") == [f"note: {refusal}"]


def test_findings_report_redacts_a_host_in_a_pr_open_failure_line() -> None:
    lines = handoff.review_finding_lines("pr-open: gh failed against https://api.example.com/x via 10.0.0.1\n")
    assert len(lines) == 1 and "example.com" not in lines[0] and "10.0.0.1" not in lines[0]
