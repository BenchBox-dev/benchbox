from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "_project/scripts"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


drain = _load("soundness_drain_report")
sweep = _load("green_unmerged_sweep")


class FakeClient:
    def __init__(self, *, labeled: list[int], pinned: dict[str, Any] | None) -> None:
        self.labeled = labeled
        self.pinned = pinned
        self.calls: list[tuple[str, str, Any]] = []

    def get_all(self, path: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        if params == {"labels": drain.DRAIN_LABEL, "state": "open"}:
            return [{"number": n, "pull_request": {}} for n in self.labeled]
        return [self.pinned] if self.pinned else []

    def get_one(self, path: str) -> Any:
        return {"name": drain.DRAIN_LABEL}

    def post(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append(("POST", path, body))
        return {"number": 77}

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append(("PATCH", path, body))
        return {}

    def delete(self, path: str) -> Any:
        self.calls.append(("DELETE", path, None))
        return {}


def _classified(number: int) -> Any:
    return drain.ClassifiedPR(
        number=number,
        title=f"pr {number}",
        html_url=f"https://github.com/owner/repo/pull/{number}",
        draft=False,
        required_green=True,
        soundness_gated=True,
        auto_merge_enabled=False,
        review_requested_owner=False,
        awaiting_owner=True,
        idle_hours=100.0,
        park_time_hours=100.0,
        qualifies=True,
    )


def _run_main(monkeypatch: pytest.MonkeyPatch, client: FakeClient, ready: list[Any], argv: list[str]) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def classify_all(prs: list[Any], now: dt.datetime, **kwargs: Any) -> list[Any]:
        seen.update(kwargs)
        return ready

    monkeypatch.setattr(drain, "resolve_token", lambda: "test-token")
    monkeypatch.setattr(drain, "GitHubClient", lambda token: client)
    monkeypatch.setattr(drain, "fetch_open_prs", lambda *args: [])
    monkeypatch.setattr(drain, "classify_all", classify_all)
    assert drain.main(["--repo", "owner/repo", *argv]) == 0
    return seen


def _capture_headers(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"ok": True}).encode()

    def urlopen(req: urllib.request.Request, timeout: int) -> Response:
        assert timeout == 30
        sent.append({k.lower(): v for k, v in req.header_items()})
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return sent


def test_both_scripts_share_the_token_resolver_and_transport() -> None:
    assert drain.resolve_token is sweep.resolve_token
    assert drain.GitHubClient._request is sweep.GitHubClient._request


def test_token_resolution_prefers_github_token_over_gh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "primary")
    monkeypatch.setenv("GH_TOKEN", "secondary")
    assert drain.resolve_token() == "primary"
    monkeypatch.delenv("GITHUB_TOKEN")
    assert sweep.resolve_token() == "secondary"


def test_each_client_keeps_its_own_user_agent_and_the_sweep_forwards_accept(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_headers(monkeypatch)
    drain.GitHubClient("tok").get_one("repos/o/r")
    sweep.GitHubClient("tok").get_one("repos/o/r")
    sweep.GitHubClient("tok")._request("GET", "https://api.github.com/x", accept=sweep.TIMELINE_ACCEPT)
    drain_headers, sweep_headers, timeline_headers = sent
    assert drain_headers["user-agent"] == "benchbox-soundness-drain-report"
    assert sweep_headers["user-agent"] == "benchbox-green-unmerged-sweep"
    assert drain_headers["accept"] == sweep_headers["accept"] == "application/vnd.github+json"
    assert timeline_headers["accept"] == sweep.TIMELINE_ACCEPT
    assert drain_headers["authorization"] == "Bearer tok"


def test_idle_hours_reaches_the_classifier_and_read_only_run_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(labeled=[5], pinned=None)
    seen = _run_main(monkeypatch, client, [_classified(1)], ["--idle-hours", "12.5"])
    assert seen["idle_threshold_hours"] == 12.5
    assert client.calls == []


def test_apply_syncs_labels_and_upserts_the_digest_when_prs_qualify(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(labeled=[5], pinned=None)
    _run_main(monkeypatch, client, [_classified(1)], ["--apply"])
    assert client.calls[0] == ("POST", "repos/owner/repo/issues/1/labels", {"labels": [drain.DRAIN_LABEL]})
    assert client.calls[1] == ("DELETE", f"repos/owner/repo/issues/5/labels/{drain.DRAIN_LABEL}", None)
    assert client.calls[2][:2] == ("POST", "repos/owner/repo/issues")
    assert client.calls[2][2]["title"] == drain.PINNED_ISSUE_TITLE


def test_apply_with_an_empty_queue_marks_the_digest_empty_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = {"number": 3, "title": drain.PINNED_ISSUE_TITLE, "body": f"{drain.DIGEST_BODY_MARKER}\n- #1 item"}
    client = FakeClient(labeled=[], pinned=stale)
    _run_main(monkeypatch, client, [], ["--apply"])
    assert [(m, p) for m, p, _ in client.calls] == [("PATCH", "repos/owner/repo/issues/3")]

    empty = {**stale, "body": f"{drain.DIGEST_BODY_MARKER}\nQueue is empty"}
    quiet = FakeClient(labeled=[], pinned=empty)
    _run_main(monkeypatch, quiet, [], ["--apply"])
    assert quiet.calls == []
