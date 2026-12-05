from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import check_sqlglot_upstream_freshness as freshness
from scripts.check_sqlglot_upstream_freshness import check, evaluate, main, upstream_commit_date

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PINNED = "a" * 40
NEWER = "b" * 40
NEWEST = "c" * 40
NOW = datetime(2026, 10, 18, 12, tzinfo=UTC)
LONG_AGO = datetime(2026, 9, 1, tzinfo=UTC)
PIN = {"upstream_sha": PINNED, "repository": "https://example.test/fork"}
OLDER_THAN_UPSTREAM = {"v30.23.0": PINNED, "v30.24.0": NEWER}

TAGGED = datetime(2026, 12, 4, 14, 29, 7, tzinfo=UTC)
GRACE_ENDS = "2026-12-07T14:29:07Z"
ADOPTION_TAGS = {"v30.37.0": PINNED, "v30.38.0": NEWER}


def committed_on(moment: datetime, asked: list[str] | None = None):
    def lookup(tag: str) -> datetime:
        if asked is not None:
            asked.append(tag)
        return moment

    return lookup


def no_lookup(tag: str) -> datetime:
    raise AssertionError(f"the commit date of {tag} must not be fetched")


def waiver(tag: str, approved: str = "2026-10-10", expires: str = "2026-11-05", reason: str = "refresh scheduled"):
    return {"tag": tag, "reason": reason, "approved": approved, "expires": expires}


def test_pin_on_newest_tag_passes_without_a_warning_or_a_date_lookup() -> None:
    assert evaluate(PIN, {"v30.9.0": "0" * 40, "v30.23.0": PINNED}, [], NOW, no_lookup) == ([], None)


def test_newer_final_tag_past_the_grace_period_fails_naming_both_tags() -> None:
    tags = {"v30.23.0": PINNED, "v30.24.0": NEWER, "v30.25.0": NEWEST}
    (problem,), warning = evaluate(PIN, tags, [], NOW, committed_on(LONG_AGO))
    assert "v30.23.0" in problem and "v30.25.0" in problem and "waiver" in problem
    assert warning is None


def test_tags_compare_numerically_not_lexically() -> None:
    tags = {"v30.9.0": PINNED, "v30.10.0": NEWER}
    assert evaluate(PIN, tags, [], NOW, committed_on(LONG_AGO))[0]


@pytest.mark.parametrize("age", [timedelta(hours=1), timedelta(hours=71, minutes=59)])
def test_within_the_grace_period_passes_with_a_warning_naming_the_deadline(age: timedelta) -> None:
    problems, warning = evaluate(PIN, ADOPTION_TAGS, [], TAGGED + age, committed_on(TAGGED))
    assert problems == []
    assert warning is not None
    assert "v30.37.0" in warning and "v30.38.0" in warning
    assert "2026-12-04T14:29:07Z" in warning and GRACE_ENDS in warning


@pytest.mark.parametrize("age", [timedelta(hours=72), timedelta(hours=72, seconds=1), timedelta(days=10)])
def test_from_the_end_of_the_grace_period_fails_saying_when_it_ended(age: timedelta) -> None:
    (problem,), warning = evaluate(PIN, ADOPTION_TAGS, [], TAGGED + age, committed_on(TAGGED))
    assert warning is None
    assert "v30.37.0" in problem and "v30.38.0" in problem and "waiver" in problem
    assert f"ended {GRACE_ENDS}" in problem


def test_grace_period_counts_from_the_oldest_newer_tag_not_the_newest() -> None:
    asked: list[str] = []
    tags = {"v30.37.0": PINNED, "v30.38.0": NEWER, "v30.39.0": NEWEST}
    now = TAGGED + timedelta(hours=73)
    (problem,), warning = evaluate(PIN, tags, [], now, committed_on(TAGGED, asked))
    assert asked == ["v30.38.0"]
    assert warning is None
    assert "v30.39.0 is released" in problem and "grace period for v30.38.0" in problem


def test_waiver_for_the_newest_tag_passes_after_the_grace_period_without_a_date_lookup() -> None:
    now = TAGGED + timedelta(days=5)
    waivers = [waiver("v30.38.0", approved="2026-12-05", expires="2026-12-20")]
    assert evaluate(PIN, ADOPTION_TAGS, waivers, now, no_lookup) == ([], None)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("cannot read the commit date of upstream v30.38.0: fatal: couldn't find remote ref"),
        OSError("git not found"),
        subprocess.TimeoutExpired(["git", "fetch"], 120),
    ],
)
def test_unreadable_commit_date_fails_closed(error: Exception) -> None:
    def failing(tag: str) -> datetime:
        raise error

    (problem,), warning = evaluate(PIN, ADOPTION_TAGS, [], TAGGED + timedelta(hours=1), failing)
    assert warning is None
    assert str(error) in problem and "grace period for v30.38.0 cannot be measured" in problem


def test_commit_date_in_the_future_counts_as_now() -> None:
    now = TAGGED - timedelta(days=3)
    problems, warning = evaluate(PIN, ADOPTION_TAGS, [], now, committed_on(TAGGED))
    assert problems == []
    assert warning is not None
    assert "committed 2026-12-01T14:29:07Z" in warning and "ends 2026-12-04T14:29:07Z" in warning
    assert GRACE_ENDS not in warning


def test_invalid_waiver_still_fails_inside_the_grace_period() -> None:
    waivers = [waiver("v30.38.0", approved="2026-12-20", expires="2026-12-30")]
    problems, warning = evaluate(PIN, ADOPTION_TAGS, waivers, TAGGED + timedelta(hours=1), committed_on(TAGGED))
    assert problems == ["waiver for v30.38.0: approval date 2026-12-20 is in the future"]
    assert warning is not None


@pytest.mark.parametrize(
    ("waivers", "passes"),
    [
        ([waiver("v30.24.0")], True),
        ([waiver("v30.24.0", expires="2026-10-18")], True),
        ([waiver("v30.24.0", approved="2026-10-01", expires="2026-10-17")], False),
        ([waiver("v30.23.5")], False),
        ([waiver("v30.24.0", approved="2026-10-01", expires="2026-12-01")], False),
        ([waiver("v30.24.0", approved="2030-01-01", expires="2030-01-20")], False),
        ([waiver("v30.24.0", reason="  ")], False),
        ([{"tag": "v30.24.0"}], False),
        ("v30.24.0", False),
    ],
)
def test_waiver_applies_only_to_the_latest_tag_within_its_window(waivers: object, passes: bool) -> None:
    problems, _ = evaluate(PIN, OLDER_THAN_UPSTREAM, waivers, NOW, committed_on(LONG_AGO))
    assert (problems == []) is passes


def test_waiver_for_superseded_tag_does_not_cover_a_newer_release() -> None:
    tags = {"v30.23.0": PINNED, "v30.24.0": NEWER, "v30.25.0": NEWEST}
    assert evaluate(PIN, tags, [waiver("v30.24.0")], NOW, committed_on(LONG_AGO))[0]


@pytest.mark.parametrize("pin", [{}, {"upstream_sha": "short"}, {"upstream_sha": "d" * 40}])
def test_pin_that_is_not_an_upstream_release_commit_fails(pin: dict[str, str]) -> None:
    assert evaluate(pin, {"v30.23.0": PINNED}, [], NOW, no_lookup)[0]


def write_root(root: Path, waivers: list[dict[str, str]]) -> None:
    (root / "benchbox/_vendor").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "benchbox/_vendor/sqlglot.json").write_text(json.dumps(PIN))
    (root / "scripts/sqlglot_refresh_waiver.json").write_text(json.dumps({"schema": 1, "waivers": waivers}))


def test_unreachable_upstream_fails_closed(tmp_path: Path) -> None:
    write_root(tmp_path, [])

    def unreachable() -> dict[str, str]:
        raise RuntimeError("cannot list upstream tags: offline")

    assert check(tmp_path, unreachable, no_lookup, NOW) == (["cannot list upstream tags: offline"], None)


@pytest.mark.parametrize("line", ["release/0.5.x", "release/12.34.x"])
def test_a_maintenance_line_keeps_the_tag_wheel_without_asking_upstream(tmp_path: Path, line: str) -> None:
    write_root(tmp_path, [])

    def forbidden() -> dict[str, str]:
        raise AssertionError("a maintenance line must not query upstream")

    assert check(tmp_path, forbidden, no_lookup, NOW, line=line) == ([], None)
    assert check(tmp_path, lambda: OLDER_THAN_UPSTREAM, committed_on(LONG_AGO), NOW)[0] != []


def test_develop_and_an_unspecified_line_keep_the_freshness_requirement(tmp_path: Path) -> None:
    write_root(tmp_path, [])
    assert check(tmp_path, lambda: OLDER_THAN_UPSTREAM, committed_on(LONG_AGO), NOW, line="develop")[0]
    assert check(tmp_path, lambda: OLDER_THAN_UPSTREAM, committed_on(LONG_AGO), NOW, line=None)[0]


@pytest.mark.parametrize("line", ["release/0.5", "release/0.5.x/extra", "main", "release/a.b.x", ""])
def test_a_line_that_is_neither_develop_nor_a_maintenance_line_is_refused(tmp_path: Path, line: str) -> None:
    write_root(tmp_path, [])
    (problem,), _ = check(tmp_path, lambda: {"v30.23.0": PINNED}, no_lookup, NOW, line=line)
    assert "maintenance line" in problem


def test_check_reads_pin_and_waiver_files(tmp_path: Path) -> None:
    write_root(tmp_path, [waiver("v30.24.0")])
    assert check(tmp_path, lambda: OLDER_THAN_UPSTREAM, no_lookup, NOW) == ([], None)


@pytest.fixture
def adoption_upstream(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(freshness, "list_upstream_tags", lambda: ADOPTION_TAGS)
    monkeypatch.setattr(freshness, "upstream_commit_date", committed_on(TAGGED))

    def at(moment: datetime) -> None:
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None) -> datetime:
                return moment

        monkeypatch.setattr(freshness, "datetime", Clock)

    return at


def test_main_warns_on_stderr_during_the_grace_period_and_fails_after_it(
    tmp_path: Path, adoption_upstream, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_root(tmp_path, [])
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    adoption_upstream(TAGGED + timedelta(hours=1))
    assert main(["--root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.err.startswith("sqlglot upstream freshness WARNING") and GRACE_ENDS in captured.err
    assert "::warning" not in captured.err and captured.out == ""

    adoption_upstream(TAGGED + timedelta(hours=72))
    assert main(["--root", str(tmp_path)]) == 1
    assert f"ended {GRACE_ENDS}" in capsys.readouterr().err


def test_main_emits_a_github_warning_annotation_in_actions(
    tmp_path: Path, adoption_upstream, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_root(tmp_path, [])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    adoption_upstream(TAGGED + timedelta(hours=1))
    assert main(["--root", str(tmp_path)]) == 0
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("::warning title=SQLGlot upstream freshness grace period::") and GRACE_ENDS in line


def test_main_skips_the_check_on_a_maintenance_line_and_enforces_it_on_develop(
    tmp_path: Path, adoption_upstream, capsys: pytest.CaptureFixture[str]
) -> None:
    write_root(tmp_path, [])
    adoption_upstream(TAGGED + timedelta(days=4))
    assert main(["--root", str(tmp_path), "--line", "release/0.5.x"]) == 0
    assert "SKIPPED" in capsys.readouterr().out
    assert main(["--root", str(tmp_path), "--line", "develop"]) == 1
    assert main(["--root", str(tmp_path)]) == 1


def test_main_passes_quietly_on_the_newest_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_root(tmp_path, [])
    monkeypatch.setattr(freshness, "list_upstream_tags", lambda: {"v30.23.0": PINNED})
    monkeypatch.setattr(freshness, "upstream_commit_date", no_lookup)
    assert main(["--root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "OK" in captured.out and captured.err == ""


def git(cwd: Path, *args: str, date: str | None = None) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    if date:
        env |= {"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=True,
    )


@pytest.fixture
def local_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "upstream"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "commit", "-q", "--allow-empty", "-m", "release", date="2026-12-04T16:29:07+02:00")
    git(repo, "tag", "v30.38.0")
    git(repo, "commit", "-q", "--allow-empty", "-m", "next", date="2026-12-06T09:00:00+00:00")
    git(repo, "tag", "-a", "v30.39.0", "-m", "annotated", date="2026-12-09T09:00:00+00:00")
    monkeypatch.setattr(freshness, "UPSTREAM_REPOSITORY", repo.as_uri())
    return repo


def test_commit_date_is_read_from_the_tagged_commit(local_upstream: Path) -> None:
    assert upstream_commit_date("v30.38.0") == TAGGED
    assert upstream_commit_date("v30.39.0") == datetime(2026, 12, 6, 9, tzinfo=UTC)


def test_missing_upstream_tag_raises_a_readable_error(local_upstream: Path) -> None:
    with pytest.raises(RuntimeError, match="cannot read the commit date of upstream v30.40.0"):
        upstream_commit_date("v30.40.0")
