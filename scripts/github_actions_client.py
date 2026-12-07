from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import NamedTuple

API_CALL_BUDGET = 45
EXCLUDED_RUN_CONCLUSIONS = frozenset({"cancelled", "skipped", "stale"})
USER_AGENT = "benchbox-github-actions-client"
HTTP_TIMEOUT_SECONDS = 60


class GitHubApiError(RuntimeError):
    pass


class BudgetExceeded(GitHubApiError):
    pass


class Response(NamedTuple):
    status: int
    headers: dict[str, str]
    body: bytes


Transport = Callable[[str, str, dict[str, str], bytes | None], Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return Response(response.status, {k.lower(): v for k, v in response.headers.items()}, response.read())
    except urllib.error.HTTPError as error:
        return Response(error.code, {k.lower(): v for k, v in error.headers.items()}, error.read())
    except (urllib.error.URLError, TimeoutError) as error:
        raise GitHubApiError(f"GitHub request failed for {url}: {error}") from error


class GitHubApi:
    def __init__(
        self,
        repository: str,
        token: str,
        api_url: str = "https://api.github.com",
        budget: int = API_CALL_BUDGET,
        transport: Transport = urllib_transport,
    ):
        self.repository = repository
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.budget = budget
        self.transport = transport
        self.calls = 0

    @property
    def remaining(self) -> int:
        return self.budget - self.calls

    def _spend(self) -> None:
        if self.calls >= self.budget:
            raise BudgetExceeded(f"GitHub API call budget of {self.budget} exceeded")
        self.calls += 1

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def request(self, method: str, path: str, payload: dict | None = None) -> Response:
        self._spend()
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = self._headers()
        if body is not None:
            headers["Content-Type"] = "application/json"
        response = self.transport(method, f"{self.api_url}{path}", headers, body)
        if response.status >= 400:
            raise GitHubApiError(f"GitHub API {method} {path} failed with status {response.status}")
        return response

    def json(self, method: str, path: str, payload: dict | None = None):
        return json.loads(self.request(method, path, payload).body or b"null")

    def download(self, path: str) -> bytes:
        response = self.request("GET", path)
        location = response.headers.get("location")
        if response.status not in (301, 302, 303, 307, 308) or not location:
            return response.body
        blob = self.transport("GET", location, {"User-Agent": USER_AGENT}, None)
        if blob.status >= 400:
            raise GitHubApiError(f"Artifact download failed with status {blob.status}")
        return blob.body


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def even_sample(items: Sequence, count: int) -> list:
    if count <= 0:
        return []
    if count >= len(items):
        return list(items)
    if count == 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (count - 1)
    return [items[round(index * step)] for index in range(count)]
