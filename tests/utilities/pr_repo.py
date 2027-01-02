from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

requires_make = pytest.mark.skipif(os.name == "nt" or shutil.which("make") is None, reason="needs POSIX make and sh")


class PrRepo:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.root = tmp_path / "work"
        self.bin_dir = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        self._create_repo()
        self._create_stubs()

    def git(self, *args: str, cwd: Path | None = None) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        return subprocess.run(
            ["git", *args], cwd=cwd or self.root, check=True, capture_output=True, encoding="utf-8", env=env
        ).stdout.strip()

    def commit(self, name: str, content: str) -> str:
        (self.root / name).write_text(content, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", f"fix: {name}")
        return self.git("rev-parse", "HEAD")

    def set_remote_branch(self, branch: str, files: dict[str, str] | None = None) -> str:
        current = self.git("branch", "--show-current")
        self.git("checkout", "-q", "--detach", "develop")
        for name, content in (files or {}).items():
            self.commit(name, content)
        sha = self.git("rev-parse", "HEAD")
        self.git("update-ref", f"refs/remotes/origin/{branch}", sha)
        self.git("checkout", "-q", current)
        return sha

    def calls(self, prefix: str = "") -> list[str]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [line for line in lines if line.startswith(prefix)]

    def make(self, target: str, *assignments: str, **stub_status: int) -> subprocess.CompletedProcess[str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"BASE", "EVIDENCE", "READY", "BENCHBOX_TEST_SESSION_OWNER"}
            and not key.startswith(("GIT_", "PR_OPEN_", "MAKE", "MFLAGS"))
        }
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env['PATH']}"
        env["BENCHBOX_MAKE_TIMINGS"] = "0"
        env.update({key.upper(): str(value) for key, value in stub_status.items()})
        return subprocess.run(
            ["make", "-s", target, f"MAKE={self.bin_dir / 'submake'}", *assignments],
            cwd=self.root,
            env=env,
            encoding="utf-8",
            capture_output=True,
            check=False,
            timeout=120,
        )

    def _create_repo(self) -> None:
        (self.root / "scripts").mkdir(parents=True)
        shutil.copy(ROOT / "Makefile", self.root / "Makefile")
        shutil.copytree(ROOT / "make", self.root / "make")
        for helper in ("make_timing_shell.sh", "pr_base.py"):
            shutil.copy(ROOT / "scripts" / helper, self.root / "scripts" / helper)
        (self.root / "scripts" / "agent_write_preflight.sh").write_text("exit 0\n", encoding="utf-8")
        (self.root / "_project" / "decisions").mkdir(parents=True)
        (self.root / "_project" / "decisions" / ".keep").write_text("", encoding="utf-8")
        for args in (
            ["init", "-q", "-b", "develop"],
            ["config", "user.email", "test@example.com"],
            ["config", "user.name", "Test"],
            ["config", "commit.gpgsign", "false"],
            ["remote", "add", "origin", "https://github.com/BenchBox-dev/BenchBox.git"],
            ["config", "protocol.allow", "never"],
            ["add", "-A"],
        ):
            self.git(*args)
        self.commit("file.txt", "x\n")
        self.git("checkout", "-q", "-b", "fix/thing")
        self.commit("file.txt", "mine\n")

    def _create_stubs(self) -> None:
        self.bin_dir.mkdir()
        log = self.log.as_posix()
        real_git = shutil.which("git")
        real_make = shutil.which("make")
        submake = self.bin_dir / "submake"
        stubs = {
            "git": f'case "$1" in fetch|push) echo "git $*" >> {log}; exit 0 ;; esac\nexec {real_git} "$@"',
            "gh": "exit 0",
            "uv": 'shift; [ "$1" = -- ] && shift; shift\nexec python3 "$@"',
            "python3": f"""echo "python3 $*" >> {log}
case "$1" in
  scripts/pr_base.py) exec "{sys.executable}" "$@" ;;
  scripts/trunk_revert.py) echo ready; exit "${{TRUNK_GATE_STATUS:-0}}" ;;
  scripts/pr_open_rest.py) echo "created 1 https://github.com/o/r/pull/1" ;;
esac
exit 0""",
            "submake": f"""echo "make $*" >> {log}
case "$*" in
  *pr-open*) exec {real_make} "$@" MAKE={submake} ;;
  *pr-conflict-scan*) exit "${{SCAN_STATUS:-0}}" ;;
esac
exit 0""",
        }
        for name, body in stubs.items():
            stub = self.bin_dir / name
            stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            stub.chmod(0o755)
