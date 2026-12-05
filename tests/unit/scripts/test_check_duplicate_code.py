from __future__ import annotations

import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_script():
    name = "check_duplicate_code_under_test"
    path = REPO_ROOT / "scripts" / "check_duplicate_code.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dup = _load_script()


class TestDeltaVerdict:
    def test_unchanged_not_increased(self):
        increased, delta = dup.delta_verdict(100, 100)
        assert increased is False
        assert delta == 0

    def test_decrease_not_increased(self):
        increased, delta = dup.delta_verdict(100, 80)
        assert increased is False
        assert delta == -20

    def test_increase_detected(self):
        increased, delta = dup.delta_verdict(100, 150)
        assert increased is True
        assert delta == 50


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_repo_with_clone(tmp_path: Path) -> Path:

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    package = repo / "benchbox"
    package.mkdir()

    body = textwrap.dedent(
        """\
        def clone_a(x):
            a = x + 1
            b = a * 2
            c = b - 3
            d = c // 4
            e = d + 5
            f = e * 6
            g = f - 7
            h = g // 8
            return h + 9

        def clone_b(y):
            a = y + 1
            b = a * 2
            c = b - 3
            d = c // 4
            e = d + 5
            f = e * 6
            g = f - 7
            h = g // 8
            return h + 9
        """
    )
    (package / "mod.py").write_text(body, encoding="utf-8")
    _git(repo, "add", "benchbox/mod.py")
    _git(repo, "commit", "-m", "base")
    return repo


class TestMaterializeAndScan:
    def test_materialize_source_at_ref(self, tmp_path: Path):
        repo = _init_repo_with_clone(tmp_path)
        sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        dest = tmp_path / "extract"
        root = dup.materialize_source_at_ref(repo, sha, "benchbox", dest)
        assert root.is_dir()
        assert (root / "mod.py").is_file()

    def test_scan_finds_duplicate_group(self, tmp_path: Path):
        repo = _init_repo_with_clone(tmp_path)
        groups, stats = dup._scan_stats(
            repo / "benchbox",
            min_lines=10,
            exclude_patterns=[],
            ignore_function_names=[],
            ignore_rules=[],
        )
        assert stats["groups"] >= 1
        assert stats["duplicated_lines"] > 0
        assert groups


def _merge_ref(repo: Path, pr_file: str, pr_body: str, develop_file: str, develop_body: str) -> None:
    _git(repo, "tag", "event-base")
    develop = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "pr")
    (repo / "benchbox" / pr_file).write_text(pr_body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pr")
    _git(repo, "checkout", "-q", develop)
    (repo / "benchbox" / develop_file).write_text(develop_body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "develop moved on")
    _git(repo, "checkout", "-q", "--detach")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge ref", "pr")


def _clone(name: str) -> str:
    return textwrap.dedent(
        f"""\
        def {name}(z):
            a = z + 1
            b = a * 2
            c = b - 3
            d = c // 4
            e = d + 5
            f = e * 6
            g = f - 7
            h = g // 8
            return h + 9
        """
    )


class TestDeltaMergeRef:
    ARGS = ["--delta-vs", "event-base", "--source-root", "benchbox", "--min-lines", "10"]

    def test_develop_drift_is_not_charged_to_the_pull_request(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        repo = _init_repo_with_clone(tmp_path)
        _merge_ref(repo, "other.py", "X = 1\n", "drift.py", _clone("clone_c"))
        monkeypatch.chdir(repo)
        monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
        assert dup.main(self.ARGS) == 1
        capsys.readouterr()
        monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
        assert dup.main(self.ARGS) == 0
        assert "did not increase" in capsys.readouterr().out

    def test_the_pull_requests_own_clone_is_still_charged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        repo = _init_repo_with_clone(tmp_path)
        _merge_ref(repo, "added.py", _clone("clone_c"), "drift.py", "X = 1\n")
        monkeypatch.chdir(repo)
        monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
        assert dup.main(self.ARGS) == 1
        assert "increased" in capsys.readouterr().out

    def test_unrelated_histories_fall_back_to_the_base_tip(self, tmp_path: Path):
        repo = _init_repo_with_clone(tmp_path)
        tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "-q", "--orphan", "unrelated")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "unrelated")
        assert dup.resolve_delta_base_sha(repo, tip) == tip


class TestDeltaCli:
    def test_delta_pass_when_unchanged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        repo = _init_repo_with_clone(tmp_path)
        monkeypatch.chdir(repo)

        code = dup.main(["--delta-vs", "HEAD", "--source-root", "benchbox", "--min-lines", "10"])
        out = capsys.readouterr().out
        assert code == 0
        assert "PASS" in out
        assert "did not increase" in out

    def test_delta_fail_when_new_clone_added(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        repo = _init_repo_with_clone(tmp_path)

        extra = textwrap.dedent(
            """\

            def clone_c(z):
                a = z + 1
                b = a * 2
                c = b - 3
                d = c // 4
                e = d + 5
                f = e * 6
                g = f - 7
                h = g // 8
                return h + 9
            """
        )
        mod = repo / "benchbox" / "mod.py"
        mod.write_text(mod.read_text(encoding="utf-8") + extra, encoding="utf-8")
        monkeypatch.chdir(repo)
        code = dup.main(["--delta-vs", "HEAD", "--source-root", "benchbox", "--min-lines", "10"])
        out = capsys.readouterr().out
        assert code == 1
        assert "FAIL" in out
        assert "increased" in out

    def test_delta_report_only_exits_zero_on_increase(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        repo = _init_repo_with_clone(tmp_path)
        extra = textwrap.dedent(
            """\

            def clone_c(z):
                a = z + 1
                b = a * 2
                c = b - 3
                d = c // 4
                e = d + 5
                f = e * 6
                g = f - 7
                h = g // 8
                return h + 9
            """
        )
        mod = repo / "benchbox" / "mod.py"
        mod.write_text(mod.read_text(encoding="utf-8") + extra, encoding="utf-8")
        monkeypatch.chdir(repo)
        code = dup.main(["--delta-vs", "HEAD", "--source-root", "benchbox", "--min-lines", "10", "--report-only"])
        assert code == 0
        assert "FAIL" in capsys.readouterr().out

    def test_missing_base_ref_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        repo = _init_repo_with_clone(tmp_path)
        monkeypatch.chdir(repo)
        code = dup.main(["--delta-vs", "refs/does-not-exist", "--source-root", "benchbox"])
        err = capsys.readouterr().err
        assert code == 1
        assert "cannot resolve" in err or "error" in err
