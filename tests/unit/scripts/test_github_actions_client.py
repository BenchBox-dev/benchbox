from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from scripts import github_actions_client as client

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO = "BenchBox-dev/benchbox"


class FakeGitHub:
    def __init__(self) -> None:
        self.artifacts: dict[int, bytes] = {}
        self.issues: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.statuses: dict[str, int] = {}

    def transport(self, method, url, headers, body):
        path = url.split("//", 1)[1].split("/", 1)[1]
        path = "/" + path
        self.requests.append((method, path))
        self.last_headers = headers
        if url.startswith("https://blob.example/"):
            return client.Response(200, {}, self.artifacts[int(path.strip("/"))])
        if "/actions/artifacts/" in path and path.endswith("/zip"):
            return client.Response(302, {"location": f"https://blob.example/{path.split('/')[-2]}"}, b"")
        status = self.statuses.get(path, 200)
        return client.Response(status, {}, json.dumps(self.issues).encode("utf-8"))

    def api(self, budget: int = client.API_CALL_BUDGET, token: str = "token") -> client.GitHubApi:
        return client.GitHubApi(REPO, token, "https://api.example", budget, self.transport)


def test_budget_is_a_hard_cap_on_the_client() -> None:
    fake = FakeGitHub()
    api = fake.api(budget=2)
    api.json("GET", "/repos/x/issues")
    api.json("GET", "/repos/x/issues")
    assert api.remaining == 0
    with pytest.raises(client.BudgetExceeded):
        api.json("GET", "/repos/x/issues")
    assert api.calls == 2 and len(fake.requests) == 2


def test_artifact_download_redirect_is_not_an_api_call() -> None:
    fake = FakeGitHub()
    fake.artifacts[5] = b"payload"
    api = fake.api()
    assert api.download("/repos/x/actions/artifacts/5/zip") == b"payload"
    assert api.calls == 1


def test_http_errors_raise_the_client_error() -> None:
    fake = FakeGitHub()
    fake.statuses["/repos/x/issues"] = 502
    with pytest.raises(client.GitHubApiError, match="status 502"):
        fake.api().json("GET", "/repos/x/issues")


def test_requests_carry_the_token_and_json_payloads() -> None:
    fake = FakeGitHub()
    fake.api().request("POST", "/repos/x/issues", {"title": "t"})
    assert fake.last_headers["Authorization"] == "Bearer token"
    assert fake.last_headers["Content-Type"] == "application/json"
    fake.api(token="").request("GET", "/repos/x/issues")
    assert "Authorization" not in fake.last_headers


def test_timestamps_round_trip_in_utc() -> None:
    parsed = client.parse_timestamp("2026-10-25T19:00:00Z")
    assert parsed == datetime(2026, 10, 25, 19, tzinfo=timezone.utc)
    assert client.format_timestamp(parsed) == "2026-10-25T19:00:00Z"
    assert client.parse_timestamp(None) is None
    assert client.parse_timestamp("") is None


def test_even_sample_spreads_picks_across_the_items() -> None:
    items = list(range(10))
    assert client.even_sample(items, 0) == []
    assert client.even_sample(items, 20) == items
    assert client.even_sample(items, 1) == [5]
    assert client.even_sample(items, 4) == [0, 3, 6, 9]


def test_cancelled_skipped_and_stale_runs_are_excluded_conclusions() -> None:
    assert {"cancelled", "skipped", "stale"} == set(client.EXCLUDED_RUN_CONCLUSIONS)
