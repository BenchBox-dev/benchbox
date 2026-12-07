from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import merge_group_identity as identity

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO = "BenchBox-dev/BenchBox"
BASE, GROUP, PR_HEAD, WRONG = (char * 40 for char in "abcd")
REF = f"refs/heads/gh-readonly-queue/develop/pr-17-{BASE}"


@pytest.fixture
def event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    event = {
        "action": "checks_requested",
        "repository": {"full_name": REPO},
        "merge_group": {
            "head_ref": REF,
            "head_sha": GROUP,
            "base_ref": "refs/heads/develop",
            "base_sha": BASE,
        },
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event), encoding="utf-8")
    for key, value in {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_EVENT_NAME": "merge_group",
        "GITHUB_SHA": GROUP,
        "GITHUB_REF": REF,
        "GITHUB_EVENT_PATH": str(path),
    }.items():
        monkeypatch.setenv(key, value)
    return event


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    responses = {
        f"git/commits/{GROUP}": {"sha": GROUP, "parents": [{"sha": BASE}]},
        "git/ref/heads/develop": {"ref": "refs/heads/develop", "object": {"type": "commit", "sha": BASE}},
        f"git/ref/{REF.removeprefix('refs/')}": {"ref": REF, "object": {"type": "commit", "sha": GROUP}},
        "pulls/17": {
            "number": 17,
            "state": "open",
            "draft": False,
            "base": {"repo": {"full_name": REPO}, "ref": "develop", "sha": BASE},
            "head": {"sha": PR_HEAD},
            "labels": [],
        },
    }

    def read(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert args[:4] == ["gh", "api", "--hostname", "github.com"]
        path = args[4].removeprefix(f"repos/{REPO}/")
        if path not in responses:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(responses[path]).encode())

    monkeypatch.setattr(identity.subprocess, "run", read)
    return responses


def test_only_exact_live_candidate_passes(event: dict[str, Any], live: dict[str, Any]) -> None:
    assert identity.main() == 0


@pytest.mark.parametrize(
    "replacement",
    [
        {"action": "destroyed"},
        {"repository": {}},
        {"repository": {"full_name": "another/BenchBox"}},
        {"merge_group": None},
    ],
)
def test_unrelated_or_malformed_event_fails_before_api(
    event: dict[str, Any], replacement: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_read(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Invalid event reached the GitHub API")

    monkeypatch.setattr(identity.subprocess, "run", unexpected_read)
    event.update(replacement)
    Path(identity.os.environ["GITHUB_EVENT_PATH"]).write_text(json.dumps(event), encoding="utf-8")
    assert identity.main() == 1


@pytest.mark.parametrize("key,value", [("GITHUB_SHA", WRONG), ("GITHUB_REF", "refs/heads/develop")])
def test_runner_subject_must_match_event(
    event: dict[str, Any], monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(key, value)
    assert identity.main() == 1


def test_queue_ref_suffix_must_match_base_even_if_runner_ref_matches(
    event: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_read(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Wrong base suffix reached the GitHub API")

    monkeypatch.setattr(identity.subprocess, "run", unexpected_read)
    ref = REF.removesuffix(BASE) + WRONG
    event["merge_group"]["head_ref"] = ref
    monkeypatch.setenv("GITHUB_REF", ref)
    Path(identity.os.environ["GITHUB_EVENT_PATH"]).write_text(json.dumps(event), encoding="utf-8")
    assert identity.main() == 1


@pytest.mark.parametrize(
    "path,value",
    [
        (("git/ref/heads/develop", "object", "sha"), WRONG),
        ((f"git/ref/{REF.removeprefix('refs/')}", "object", "sha"), WRONG),
        ((f"git/ref/{REF.removeprefix('refs/')}", "ref"), "refs/heads/develop"),
        ((f"git/commits/{GROUP}", "sha"), WRONG),
        ((f"git/commits/{GROUP}", "parents"), [{"sha": BASE}, {"sha": WRONG}]),
        ((f"git/commits/{GROUP}", "parents", 0, "sha"), WRONG),
        (("pulls/17", "number"), 18),
        (("pulls/17", "state"), "closed"),
        (("pulls/17", "draft"), True),
        (("pulls/17", "base", "repo", "full_name"), "another/BenchBox"),
        (("pulls/17", "base", "ref"), "main"),
        (("pulls/17", "base", "sha"), WRONG),
        (("pulls/17", "head", "sha"), None),
        (("pulls/17", "labels"), None),
        (("pulls/17", "labels"), [{}]),
    ],
)
def test_stale_or_wrong_live_subject_does_not_pass(
    event: dict[str, Any], live: dict[str, Any], path: tuple[str | int, ...], value: Any
) -> None:
    target = live
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert identity.main() == 1


def test_revoked_queue_ref_does_not_pass(event: dict[str, Any], live: dict[str, Any]) -> None:
    del live[f"git/ref/{REF.removeprefix('refs/')}"]
    assert identity.main() == 1


def test_api_failure_does_not_pass(event: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(identity.subprocess, "run", unavailable)
    assert identity.main() == 1


def test_exact_live_held_pr_fails(
    event: dict[str, Any], live: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    live["pulls/17"]["labels"] = [{"name": "No-Auto-Merge"}]
    assert identity.main() == 1
    assert "PR #17 carries the durable hold label" in capsys.readouterr().err
