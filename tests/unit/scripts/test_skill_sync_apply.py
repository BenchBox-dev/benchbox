from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

import scripts.check_make_targets as make_targets
from tests.utilities.paths import REPO_ROOT
from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

SCRIPT = REPO_ROOT / "scripts" / "skill_sync_apply.sh"
TOOL = REPO_ROOT / "tools" / "skill-sync"
QUALITY_MK = REPO_ROOT / "make" / "quality.mk"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, encoding="utf-8", errors="replace"
    ).stdout


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _init(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "BenchBox Test")
    _git(repo, "config", "user.email", "test@example.com")


def _catalog(tmp_path: Path) -> tuple[Path, str, str]:
    catalog = tmp_path / "catalog"
    _init(catalog)
    skill = catalog / "skills" / "todo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("old\n", encoding="utf-8")
    old = _commit_all(catalog, "old")
    skill.write_text("new\n", encoding="utf-8")
    new = _commit_all(catalog, "new")
    return catalog, old, new


def _conf(catalog: Path, rev: str, *targets: str) -> str:
    lines = [f"target = {target}" for target in targets]
    return "\n".join([*lines, "", f"source = {catalog}", f"rev    = {rev}", "dir    = skills", "skill  = todo", ""])


def _fake_make(tmp_path: Path, log: Path) -> Path:
    fake = tmp_path / "fake-make"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(log))}\n'
        'case "$*" in\n'
        f"  *skill-sync-check*) exec make -s -f {shlex.quote(str(QUALITY_MK))} skill-sync-check "
        f"SKILL_SYNC={shlex.quote(str(TOOL))} ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _primary(tmp_path: Path, claude_target: str = ".claude/skills", agents_target: str = ".agents/skills") -> Path:
    if shutil.which("rsync") is None:
        pytest.skip("skill-sync needs rsync")
    catalog, old, new = _catalog(tmp_path)
    repo = tmp_path / "BenchBox"
    _init(repo)
    (repo / ".gitignore").write_text(".agents/\n", encoding="utf-8")
    (repo / "skill-sync.conf").write_text(_conf(catalog, new, claude_target, agents_target), encoding="utf-8")
    _skill_sync(repo, "apply")
    (repo / ".claude" / "skills" / "skill-sync.config.yaml").write_text("code: {}\n", encoding="utf-8")
    _commit_all(repo, "pinned mirror")
    stale_conf = tmp_path / "stale.conf"
    stale_conf.write_text(_conf(catalog, old, ".agents/skills"), encoding="utf-8")
    _skill_sync(repo, "apply", "-f", str(stale_conf))
    return repo


def _skill_sync(repo: Path, *args: str) -> None:
    skip_without_posix_shell()
    run_posix_shell(
        f"sh {shlex.quote(TOOL.as_posix())} {shlex.join(args)}",
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _run(repo: Path, make: Path, skill_sync: Path = TOOL, **extra: str) -> subprocess.CompletedProcess[str]:
    skip_without_posix_shell()
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BENCHBOX_ALLOW_MAIN_CLONE_WRITE", "ALLOW_MAIN_CLONE_WRITE", "BENCHBOX_EPHEMERAL_CLONE"}
    }
    return run_posix_shell(
        f"sh {shlex.quote(SCRIPT.as_posix())} {shlex.quote(str(skill_sync))}",
        cwd=repo,
        env={**env, "MAKE": str(make), **extra},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _agents_skill(repo: Path) -> str:
    return (repo / ".agents" / "skills" / "todo" / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("claude_target", "agents_target"),
    [
        (".claude/skills", ".agents/skills"),
        ("./.claude/skills/", ".agents/skills"),
        (".claude/skills", ".agents/skills # copy for other harnesses"),
    ],
    ids=["plain", "dotted-claude-target", "commented-agents-target"],
)
def test_primary_clone_refreshes_only_the_ignored_agents_copy(
    tmp_path: Path, claude_target: str, agents_target: str
) -> None:
    repo = _primary(tmp_path, claude_target, agents_target)
    log = tmp_path / "make.log"
    assert _agents_skill(repo) == "old\n"

    result = _run(repo, _fake_make(tmp_path, log))

    assert result.returncode == 0, result.stderr
    assert _agents_skill(repo) == "new\n"
    assert (repo / ".agents" / "skills" / "skill-sync.config.yaml").read_text(encoding="utf-8") == "code: {}\n"
    assert _git(repo, "status", "--porcelain") == ""
    assert "agent-write-preflight" not in log.read_text(encoding="utf-8")


def test_primary_clone_refuses_when_the_tracked_mirror_would_change(tmp_path: Path) -> None:
    repo = _primary(tmp_path)
    tracked = repo / ".claude" / "skills" / "todo" / "SKILL.md"
    tracked.write_text("hand edit\n", encoding="utf-8")
    _commit_all(repo, "drift")

    result = _run(repo, _fake_make(tmp_path, tmp_path / "make.log"))

    assert result.returncode == 1
    assert "Refusing make skill-sync in the primary clone" in result.stderr
    assert tracked.read_text(encoding="utf-8") == "hand edit\n"
    assert _agents_skill(repo) == "old\n"


def _recording_tool(tmp_path: Path, log: Path) -> Path:
    tool = tmp_path / "recording-skill-sync"
    tool.write_text(
        f'#!/bin/sh\nprintf "skill-sync %s\\n" "$*" >> {shlex.quote(str(log))}\nmkdir -p .agents/skills\n',
        encoding="utf-8",
    )
    tool.chmod(0o755)
    return tool


@pytest.mark.parametrize("linked", [True, False], ids=["linked-worktree", "primary-with-override"])
def test_write_checkouts_keep_the_preflight_and_full_apply(tmp_path: Path, linked: bool) -> None:
    repo = tmp_path / "BenchBox"
    _init(repo)
    skills = repo / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "skill-sync.config.yaml").write_text("code: {}\n", encoding="utf-8")
    _commit_all(repo, "initial")
    cwd = repo
    extra: dict[str, str] = {}
    if linked:
        cwd = tmp_path / "worktree"
        _git(repo, "worktree", "add", "-q", "-b", "fix/x", str(cwd))
    else:
        extra["BENCHBOX_ALLOW_MAIN_CLONE_WRITE"] = "1"
    log = tmp_path / "calls.log"

    result = _run(cwd, _fake_make(tmp_path, log), _recording_tool(tmp_path, log), **extra)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["-s agent-write-preflight", "skill-sync apply"]


def test_make_skill_sync_runs_the_primary_aware_script() -> None:
    makefile = make_targets.makefile_sources(REPO_ROOT)
    target = makefile.split("\nskill-sync:", maxsplit=1)[1].split("\nskill-sync-check:", maxsplit=1)[0]

    assert 'sh scripts/skill_sync_apply.sh "$(SKILL_SYNC)"' in target
