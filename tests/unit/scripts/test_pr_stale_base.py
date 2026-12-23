from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import pr_stale_base

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO = "BenchBox-dev/BenchBox"
HEAD = "a" * 40
SINCE = "2026-11-11T10:00:00Z"
SHA_NEW = "1" * 40
SHA_OLD = "2" * 40


class FakeGh:
    def __init__(
        self,
        *,
        since: str | None = SINCE,
        commits: list[str] | None = None,
        pr_files: list[str] | None = None,
        commit_files: dict[str, list[str]] | None = None,
        renames: dict[str, str] | None = None,
        fail: str | None = None,
        reopen_codes: list[int] | None = None,
    ) -> None:
        self.since = since
        self.commits = commits if commits is not None else [SHA_NEW]
        self.pr_files = pr_files or []
        self.commit_files = commit_files or {}
        self.renames = renames or {}
        self.fail = fail
        self.reopen_codes = reopen_codes or [0]
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        last = cmd[-1]
        if cmd[:3] == ["gh", "pr", "close"]:
            return 0, ""
        if cmd[:3] == ["gh", "pr", "reopen"]:
            return (self.reopen_codes.pop(0), "") if len(self.reopen_codes) > 1 else (self.reopen_codes[0], "boom")
        if self.fail and self.fail in last:
            return 1, "gh: HTTP 502"
        if "/actions/workflows/ci.yml/runs" in last:
            return 0, "" if self.since is None else self.since + "\n"
        if "/commits?sha=develop" in last:
            assert f"since={self.since}" in last
            return 0, "\n".join(self.commits)
        if last.endswith("/pulls/7/files"):
            return 0, self.listing(cmd, self.pr_files)
        if "/commits/" in last:
            return 0, self.listing(cmd, self.commit_files[last.rsplit("/", 1)[1]])
        raise AssertionError(f"unexpected command {cmd}")

    def listing(self, cmd: list[str], files: list[str]) -> str:
        reads_old_names = any("previous_filename" in part for part in cmd)
        return "\n".join([*files, *(self.renames[name] for name in files if reads_old_names and name in self.renames)])

    def refreshed(self) -> list[list[str]]:
        return [call for call in self.calls if call[:3] in (["gh", "pr", "close"], ["gh", "pr", "reopen"])]


def _refusals(gh: FakeGh) -> list[str]:
    return pr_stale_base.stale_base_refusals(gh, REPO, 7, HEAD, "develop")


def test_a_pr_without_a_ci_run_is_refused_without_refreshing_ci() -> None:
    gh = FakeGh(since=None)
    reasons = _refusals(gh)
    assert "cannot be established" in reasons[0]
    assert gh.refreshed() == []


def test_no_develop_commits_after_the_tested_base_allows_arming() -> None:
    gh = FakeGh(commits=[])
    assert _refusals(gh) == []
    assert gh.refreshed() == []


@pytest.mark.parametrize("linked", ["benchbox/helper.py", "tests/conftest.py", "pytest.ini"])
def test_a_develop_change_linked_only_by_import_or_test_config_allows_arming(linked: str) -> None:
    gh = FakeGh(pr_files=["tests/test_a.py"], commit_files={SHA_NEW: [linked]})
    assert _refusals(gh) == []
    assert gh.refreshed() == []


def test_a_develop_change_to_a_file_the_pr_changes_refuses_and_starts_fresh_ci() -> None:
    gh = FakeGh(pr_files=["benchbox/core.py"], commit_files={SHA_NEW: ["benchbox/core.py", "examples/x.md"]})
    reasons = _refusals(gh)
    assert len(reasons) == 1
    assert "benchbox/core.py" in reasons[0]
    assert "waiting for full CI run" in reasons[0]
    assert gh.refreshed() == [
        ["gh", "pr", "close", "7", "--repo", REPO],
        ["gh", "pr", "reopen", "7", "--repo", REPO],
    ]


def test_an_overlap_in_an_older_develop_commit_is_found() -> None:
    gh = FakeGh(
        commits=[SHA_NEW, SHA_OLD],
        pr_files=["benchbox/core.py"],
        commit_files={SHA_NEW: ["examples/x.md"], SHA_OLD: ["benchbox/core.py"]},
    )
    assert "benchbox/core.py" in _refusals(gh)[0]


@pytest.mark.parametrize(
    ("pr_file", "develop_file"), [("benchbox/new.py", "benchbox/old.py"), ("benchbox/old.py", "benchbox/new.py")]
)
def test_a_rename_on_either_side_counts_as_changing_the_old_file(pr_file: str, develop_file: str) -> None:
    gh = FakeGh(
        pr_files=[pr_file],
        commit_files={SHA_NEW: [develop_file]},
        renames={"benchbox/new.py": "benchbox/old.py"},
    )
    assert "benchbox/old.py" in _refusals(gh)[0]


def test_too_many_develop_commits_refuse_as_unbounded() -> None:
    gh = FakeGh(commits=[f"{n:040d}" for n in range(pr_stale_base.DEVELOP_COMMIT_LIMIT)])
    reasons = _refusals(gh)
    assert "too many to compare" in reasons[0]
    assert len(gh.refreshed()) == 2


def test_a_reopen_that_keeps_failing_is_reported_with_the_manual_step() -> None:
    gh = FakeGh(pr_files=["benchbox/core.py"], commit_files={SHA_NEW: ["benchbox/core.py"]}, reopen_codes=[1])
    reasons = _refusals(gh)
    assert "gh pr reopen 7" in reasons[0]


@pytest.mark.parametrize("fail", ["/actions/workflows/", "/commits?sha=", "/pulls/7/files", f"/commits/{SHA_NEW}"])
def test_an_unreadable_listing_fails_closed(fail: str) -> None:
    gh = FakeGh(pr_files=["benchbox/core.py"], commit_files={SHA_NEW: ["benchbox/core.py"]}, fail=fail)
    with pytest.raises(Exception, match="cannot .*HTTP 502") as raised:
        _refusals(gh)
    assert type(raised.value).__name__ == "LandingError"
    assert gh.refreshed() == []
