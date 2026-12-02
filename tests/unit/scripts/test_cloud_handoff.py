from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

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


def test_latest_handoff_status_ignores_other_contexts_and_older_states() -> None:
    statuses = [
        {"id": 3, "context": "oracle-verdict", "state": "failure", "created_at": "2026-12-02T03:00:00Z"},
        {"id": 2, "context": "cloud-handoff", "state": "failure", "created_at": "2026-12-02T02:00:00Z"},
        {"id": 1, "context": "cloud-handoff", "state": "pending", "created_at": "2026-12-02T01:00:00Z"},
    ]
    latest = handoff.latest_status(statuses)
    assert latest is not None and latest["id"] == 2
    assert handoff.final_exit(latest) == 1


@pytest.mark.parametrize(("state", "code"), [("pending", None), ("success", 0), ("failure", 1), ("error", 1)])
def test_only_final_states_end_the_wait(state: str, code: int | None) -> None:
    assert handoff.final_exit({"context": "cloud-handoff", "state": state}) == code


def test_no_status_yet_keeps_waiting() -> None:
    assert handoff.final_exit(handoff.latest_status([])) is None


def test_prompt_names_the_exact_commit_and_status_endpoint() -> None:
    prompt = handoff.render_prompt("BenchBox-dev/benchbox", "ci/fast-gate-own-tests", SHA)
    assert f"repos/BenchBox-dev/benchbox/statuses/{SHA}" in prompt
    assert "git checkout -B ci/fast-gate-own-tests origin/ci/fast-gate-own-tests" in prompt
    assert "$" not in prompt


def _repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "--quiet", "--initial-branch", "fix/example")
    git("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--quiet", "--allow-empty", "-m", "init")
    git("remote", "add", "origin", "https://github.com/acme/widgets.git")
    return tmp_path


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
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, encoding="utf-8", errors="replace", check=True
    ).stdout.strip()

    result = _start(repo)

    assert result.returncode == 0, result.stderr
    assert f"repos/acme/widgets/statuses/{head}" in result.stdout


def test_dry_run_refuses_uncommitted_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "notes.txt").write_text("draft\n", encoding="utf-8")

    result = _start(repo)

    assert result.returncode == 2
    assert "uncommitted or untracked files" in result.stderr
