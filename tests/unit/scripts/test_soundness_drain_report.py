from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "_project/scripts"


@pytest.fixture
def scripts(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    modules = {}
    for name in ("soundness_drain_report", "green_unmerged_sweep"):
        spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        modules[name] = module
    return SimpleNamespace(drain=modules["soundness_drain_report"], sweep=modules["green_unmerged_sweep"])


class FakeClient:
    def __init__(self, drain: Any, *, labeled: list[int], pinned: dict[str, Any] | None) -> None:
        self.drain = drain
        self.labeled = labeled
        self.pinned = pinned
        self.calls: list[tuple[str, str, Any]] = []

    def get_all(self, path: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        if params == {"labels": self.drain.DRAIN_LABEL, "state": "open"}:
            return [{"number": n, "pull_request": {}} for n in self.labeled]
        return [self.pinned] if self.pinned else []

    def get_one(self, path: str) -> Any:
        return {"name": self.drain.DRAIN_LABEL}

    def post(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append(("POST", path, body))
        return {"number": 77}

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append(("PATCH", path, body))
        return {}

    def delete(self, path: str) -> Any:
        self.calls.append(("DELETE", path, None))
        return {}


def _classified(drain: Any, number: int) -> Any:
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


def _run_main(
    drain: Any, monkeypatch: pytest.MonkeyPatch, client: FakeClient, ready: list[Any], argv: list[str]
) -> dict[str, Any]:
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


def test_both_scripts_share_the_token_resolver_and_transport(scripts: SimpleNamespace) -> None:
    drain, sweep = scripts.drain, scripts.sweep
    assert drain.resolve_token is sweep.resolve_token
    assert drain.GitHubClient._request is sweep.GitHubClient._request


def test_token_resolution_prefers_github_token_over_gh_token(
    scripts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain, sweep = scripts.drain, scripts.sweep
    monkeypatch.setenv("GITHUB_TOKEN", "primary")
    monkeypatch.setenv("GH_TOKEN", "secondary")
    assert drain.resolve_token() == "primary"
    monkeypatch.delenv("GITHUB_TOKEN")
    assert sweep.resolve_token() == "secondary"


def test_each_client_keeps_its_own_user_agent_and_the_sweep_forwards_accept(
    scripts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain, sweep = scripts.drain, scripts.sweep
    drain_req = drain.GitHubClient("tok").build_request("GET", "https://api.github.com/x")
    sweep_req = sweep.GitHubClient("tok").build_request("GET", "https://api.github.com/x")
    timeline_req = sweep.GitHubClient("tok").build_request(
        "GET", "https://api.github.com/x", accept=sweep.TIMELINE_ACCEPT
    )
    drain_headers, sweep_headers, timeline_headers = (
        {k.lower(): v for k, v in req.header_items()} for req in (drain_req, sweep_req, timeline_req)
    )
    assert drain_headers["user-agent"] == "benchbox-soundness-drain-report"
    assert sweep_headers["user-agent"] == "benchbox-green-unmerged-sweep"
    assert drain_headers["accept"] == sweep_headers["accept"] == "application/vnd.github+json"
    assert timeline_headers["accept"] == sweep.TIMELINE_ACCEPT
    assert drain_headers["authorization"] == "Bearer tok"


def test_idle_hours_reaches_the_classifier_and_read_only_run_writes_nothing(
    scripts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain = scripts.drain
    client = FakeClient(drain, labeled=[5], pinned=None)
    seen = _run_main(drain, monkeypatch, client, [_classified(drain, 1)], ["--idle-hours", "12.5"])
    assert seen["idle_threshold_hours"] == 12.5
    assert client.calls == []


def test_apply_syncs_labels_and_upserts_the_digest_when_prs_qualify(
    scripts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain = scripts.drain
    client = FakeClient(drain, labeled=[5], pinned=None)
    _run_main(drain, monkeypatch, client, [_classified(drain, 1)], ["--apply"])
    assert client.calls[0] == ("POST", "repos/owner/repo/issues/1/labels", {"labels": [drain.DRAIN_LABEL]})
    assert client.calls[1] == ("DELETE", f"repos/owner/repo/issues/5/labels/{drain.DRAIN_LABEL}", None)
    assert client.calls[2][:2] == ("POST", "repos/owner/repo/issues")
    assert client.calls[2][2]["title"] == drain.PINNED_ISSUE_TITLE


def test_apply_with_an_empty_queue_marks_the_digest_empty_exactly_once(
    scripts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain = scripts.drain
    stale = {"number": 3, "title": drain.PINNED_ISSUE_TITLE, "body": f"{drain.DIGEST_BODY_MARKER}\n- #1 item"}
    client = FakeClient(drain, labeled=[], pinned=stale)
    _run_main(drain, monkeypatch, client, [], ["--apply"])
    assert [(m, p) for m, p, _ in client.calls] == [("PATCH", "repos/owner/repo/issues/3")]

    empty = {**stale, "body": f"{drain.DIGEST_BODY_MARKER}\nQueue is empty"}
    quiet = FakeClient(drain, labeled=[], pinned=empty)
    _run_main(drain, monkeypatch, quiet, [], ["--apply"])
    assert quiet.calls == []
