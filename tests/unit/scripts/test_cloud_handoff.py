from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
SHA = "c1a0b00f771169df8e47aff4148d5ebccd21c356"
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
THREAD = "12345678-1234-1234-1234-123456789abc"


@pytest.mark.parametrize(
    ("claude", "codex", "chosen"),
    [
        (20, 20, "claude"),
        (20, 20.01, "codex"),
        (19.99, 20, "codex"),
        (60, 30, "claude"),
        (None, None, "claude"),
        (None, 19, "claude"),
        (None, 75, "codex"),
        (55, None, "claude"),
    ],
)
def test_auto_prefers_the_largest_eligible_reserve(claude, codex, chosen) -> None:
    assert handoff.cloud_usage.select_provider(claude, codex) == chosen


@pytest.mark.parametrize("codex", [None, 0, 19.99])
def test_auto_refuses_to_spend_below_reserve(codex) -> None:
    with pytest.raises(ValueError, match="capacity"):
        handoff.cloud_usage.select_provider(19.99, codex)


def test_quota_uses_the_tightest_live_window_and_no_extra_credits(tmp_path, monkeypatch) -> None:
    usage = handoff.cloud_usage
    primary = {"usedPercent": 40, "resetsAt": 101}
    secondary = {"usedPercent": 90, "resetsAt": 150}
    data = {
        "ordinaryUsageAllowed": True,
        "rateLimits": {"limitId": "codex", "primary": primary, "secondary": secondary},
    }
    assert usage.codex_capacity(data, 100) == 10
    assert usage.codex_capacity(data, 101) is None
    assert usage.codex_capacity(dict(data, ordinaryUsageAllowed=False), 100) is None
    path = tmp_path / "usage.json"
    monkeypatch.setenv("BENCHBOX_CLAUDE_USAGE_FILE", str(path))
    path.write_text('{"five_hour":{"used_percentage":90,"resets_at":9999999999}}', encoding="utf-8")
    assert usage.claude_remaining() == 10
    os.utime(path, (1, 1))
    assert usage.claude_remaining() == 10
    path.write_text('{"five_hour":{"used_percentage":5,"resets_at":9999999999}}', encoding="utf-8")
    assert usage.claude_remaining() is None
    windows = {k: {"used_percentage": v, "resets_at": 9999999999} for k, v in (("five_hour", 5), ("seven_day", 67))}
    path.write_text(json.dumps(windows), encoding="utf-8")
    observed = path.stat().st_mtime
    monkeypatch.setattr(usage, "time", SimpleNamespace(time=lambda: observed))
    assert usage.claude_remaining() == 33
    observed += usage.MAX_AGE
    assert usage.claude_remaining() == 33
    observed += 1
    assert usage.claude_remaining() is None


@pytest.mark.parametrize("tail", ["not-json", '{"type":"error"}', '{"type":"turn.completed"}', ""])
def test_codex_rejects_missing_or_invalid_results_even_on_exit_zero(tmp_path, tail) -> None:
    args = [sys.executable, "-c", "import sys; print(sys.argv[1])"]
    with pytest.raises(ValueError):
        handoff.cloud_codex.run(args, tail, tmp_path, pytest.fail)


def test_codex_stream_requires_a_matching_thread_and_completed_answer(tmp_path) -> None:
    events = [
        {"type": "thread.started", "thread_id": THREAD},
        {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "working"}},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "final_answer", "text": "failure: review"},
        },
        {"type": "turn.completed"},
    ]
    args = [sys.executable, "-c", "import sys; print(sys.argv[1])"]
    seen = []
    stream = "\n".join(map(json.dumps, events))
    assert handoff.cloud_codex.run(args, stream, tmp_path, seen.append) == "failure: review"
    assert seen == [THREAD]
    unphased = stream.replace('"phase": "final_answer", ', "")
    assert handoff.cloud_codex.run(args, unphased, tmp_path, seen.append) == "failure: review"
    with pytest.raises(ValueError):
        handoff.cloud_codex.run(args, stream.replace("agent_message", "tool_result"), tmp_path, seen.append)
    with pytest.raises(ValueError):
        handoff.cloud_codex.run(args, stream + "\n" + stream, tmp_path, seen.append)
    with pytest.raises(TimeoutError):
        handoff.cloud_codex.run([sys.executable, "-c", "import time; time.sleep(10)"], "", tmp_path, seen.append, 0.1)


def test_codex_pilot_correlates_reports_and_resumes_without_republishing(tmp_path, monkeypatch, capsys) -> None:
    repo, sha = _published_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")
    monkeypatch.setattr(handoff.cloud_codex, "check_cli", lambda **kwargs: None)
    monkeypatch.delenv("BENCHBOX_CLOUD_PILOT", raising=False)
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert handoff.read_report(sha) is None
    monkeypatch.setenv("BENCHBOX_CLOUD_PILOT", "1")
    monkeypatch.setenv("BENCHBOX_CODEX_ENV", "selected")

    def interrupted(args, prompt, cwd, started):
        assert args == ["codex", "exec", "--cloud", "--json", "--env", "selected"]
        assert "make pr-open" in prompt and "git commit-tree" not in prompt
        assert "publish `failure:" not in prompt and "report you published" not in prompt
        assert "return the publication failure status" in prompt and "failure: publication" in prompt
        started(THREAD)
        raise TimeoutError

    monkeypatch.setattr(handoff.cloud_codex, "run", interrupted)
    assert handoff.main(["start", "--provider", "codex"]) == 2
    pending = handoff.read_report(sha)
    assert pending and THREAD in pending[1]
    assert handoff.main(["start", "--provider", "codex"]) == 2
    assert handoff.read_report(sha) == pending
    assert handoff.main(["resume", "--sha", "a" * 40]) == 2
    original = handoff._run
    monkeypatch.setattr(handoff, "_run", lambda cmd, **kw: "[]" if cmd[0] == "gh" else original(cmd, **kw))

    def recover(args, prompt, cwd, started):
        assert args == ["codex", "exec", "resume", "--cloud", "--json", THREAD]
        assert "Read only" in prompt
        started(THREAD)
        return (
            f"{pending[0]} {sha} failure: review\nnote: token=private-value\n"
            "c1-D1 High example.py:12 Invalid input\nunfiltered output"
        )

    def unavailable(args, prompt, cwd, started):
        started(THREAD)
        return f"{pending[0]} {sha} error: environment"

    monkeypatch.setattr(handoff.cloud_codex, "run", unavailable)
    assert handoff.main(["resume", "--sha", sha]) == 2
    assert handoff.read_report(sha) == pending
    monkeypatch.setattr(handoff.cloud_codex, "run", recover)
    assert handoff.main(["resume", "--sha", sha]) == 1
    assert "private-value" not in "".join(capsys.readouterr())
    assert handoff.wait(sha, 1, 0) == 1
    output = "".join(capsys.readouterr())
    assert "c1-D1 High example.py:12 Invalid input" in output
    assert "note: <redacted>" in output
    assert "private-value" not in output and "unfiltered output" not in output
    assert handoff.read_report(sha) is None


def test_codex_success_is_bound_to_the_attempt_and_remote_head(tmp_path, monkeypatch) -> None:
    repo, sha = _published_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "pr_text", lambda number: ("fix: issue", "Clean body.", sha, "fix/example"))

    def publish(args, prompt, cwd, started):
        started(THREAD)
        attempt = re.search(r"First line: ([a-f0-9]{40})", prompt)[1]
        return f"{attempt} {sha} success: PR #42 opened"

    monkeypatch.setattr(handoff.cloud_codex, "run", publish)
    assert handoff._codex_dispatch([], "publish", "fix/example", sha) == 0
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "new")
    _git(repo, "push", "--quiet", "origin", "HEAD:refs/heads/fix/example")
    with pytest.raises(handoff.HandoffError, match="stale"):
        handoff.wait(sha, 1, 0)
    assert handoff.read_report(sha) is not None


def test_competing_attempt_cannot_replace_an_existing_reservation(tmp_path, monkeypatch) -> None:
    repo, sha = _published_repo(tmp_path)
    monkeypatch.chdir(repo)
    first = handoff.push_report(sha, "pending: first")
    second = handoff.push_report(SHA, "pending: independent")
    with pytest.raises(handoff.HandoffError):
        handoff.push_report(sha, "pending: competing")
    assert handoff.read_report(sha) == (first, "pending: first")
    assert handoff.read_report(SHA) == (second, "pending: independent")


def test_wrong_attempt_cannot_claim_an_existing_pr(tmp_path, monkeypatch) -> None:
    repo, sha = _published_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff.cloud_codex, "run", lambda *args: f"{SHA} {sha} success: PR #42 opened")
    with pytest.raises(handoff.HandoffError, match="unverified"):
        handoff._codex_dispatch([], "publish", "fix/example", sha)
    assert handoff.read_report(sha)[1].startswith("pending:")


def test_provider_pins_do_not_consult_usage_or_fall_back(tmp_path, monkeypatch, capsys) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff.cloud_usage, "automatic_provider", pytest.fail)
    assert handoff.main(["start", "--dry-run", "--provider", "claude"]) == 0
    explicit = capsys.readouterr().out
    assert handoff.main(["start", "--dry-run"]) == 0
    assert capsys.readouterr().out == explicit
    assert handoff.main(["start", "--dry-run", "--provider", "codex", "--effort", "max"]) == 2
    with pytest.raises(SystemExit):
        handoff.main(["start", "--provider", "unknown"])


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
    monkeypatch.setattr(handoff, "shutil", SimpleNamespace(which=lambda name: name))
    monkeypatch.setattr(handoff, "prepare_clone", lambda repo_slug, branch, sha, root: tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")

    def fast_session(command, clone):
        reservation, _ = handoff.read_report(sha)
        handoff.push_report(sha, "failure: review", reservation)
        return "session_01AB"

    monkeypatch.setattr(handoff, "create_session", fast_session)

    assert handoff.start(dry_run=False) == 0

    assert handoff.read_report(sha)[1] == "failure: review"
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


def test_start_stops_before_any_session_when_the_push_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _with_bare_origin(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(handoff, "repository_slug", lambda url: "acme/widgets")

    def refuse(branch: str, sha: str) -> None:
        raise handoff.HandoffError("git push failed: stale info")

    def no_session(*args, **kwargs):
        raise AssertionError("a session must not start")

    monkeypatch.setattr(handoff, "push_branch", refuse)
    monkeypatch.setattr(handoff, "create_session", no_session)

    assert handoff.main(["start"]) == 2
    assert "stale info" in capsys.readouterr().err


def _start(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "cloud_handoff.py"), "start", "--dry-run"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_dry_run_prints_the_prompt_for_the_current_commit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")

    result = _start(repo)

    assert result.returncode == 0, result.stderr
    assert f"refs/heads/cloud-handoff/{head}" in result.stdout
    assert "branch fix/example of acme/widgets" in result.stdout


def test_dry_run_refuses_uncommitted_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "notes.txt").write_text("draft\n", encoding="utf-8")

    result = _start(repo)

    assert result.returncode == 2
    assert "uncommitted or untracked files" in result.stderr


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
