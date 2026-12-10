from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("gh_conditional_under_test", SCRIPTS / "gh_conditional.py")
assert SPEC is not None and SPEC.loader is not None
gc = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gc
SPEC.loader.exec_module(gc)

READ = ["gh", "api", "--jq", ".status", "repos/o/r/actions/runs/7"]


def _response(status: str, body: str = "", etag: str | None = None) -> str:
    lines = [f"HTTP/2.0 {status}", "Server: github.com"]
    if etag:
        lines.append(f"Etag: {etag}")
    return "\r\n".join(lines) + "\r\n\r\n" + body


class Server:
    def __init__(self, *responses: tuple[int, str]) -> None:
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        return self.responses.pop(0)


def test_a_304_reuses_the_cached_body_and_sends_the_etag() -> None:
    server = Server((0, _response("200 OK", "queued\n", 'W/"a"')), (1, _response("304 Not Modified", "", '"a"')))
    reads = gc.ConditionalReads(server)

    assert reads(READ) == (0, "queued\n")
    assert reads(READ) == (0, "queued\n")

    assert server.calls[0] == ["gh", "api", "-i", *READ[2:]]
    assert server.calls[1] == ["gh", "api", "-i", "-H", 'If-None-Match: W/"a"', *READ[2:]]


def test_a_200_replaces_the_cached_body_and_etag() -> None:
    server = Server(
        (0, _response("200 OK", "queued\n", '"a"')),
        (0, _response("200 OK", "completed\n", '"b"')),
        (1, _response("304 Not Modified", "", '"b"')),
    )
    reads = gc.ConditionalReads(server)

    assert [reads(READ)[1] for _ in range(3)] == ["queued\n", "completed\n", "completed\n"]
    assert server.calls[2][4] == 'If-None-Match: "b"'


def test_each_command_has_its_own_cache_entry() -> None:
    other = [*READ[:-1], "repos/o/r/actions/runs/8"]
    server = Server((0, _response("200 OK", "one", '"a"')), (0, _response("200 OK", "two", '"b"')))
    reads = gc.ConditionalReads(server)

    assert reads(READ)[1] == "one"
    assert reads(other)[1] == "two"
    assert "-H" not in server.calls[1]


def test_a_failed_read_is_returned_and_drops_the_cache() -> None:
    failure = (1, _response("403 Forbidden", '{"message":"API rate limit exceeded"}'))
    server = Server((0, _response("200 OK", "queued", '"a"')), failure, (0, _response("200 OK", "queued", '"a"')))
    reads = gc.ConditionalReads(server)

    reads(READ)
    assert reads(READ) == failure
    assert reads(READ) == (0, "queued")
    assert "-H" not in server.calls[2]


@pytest.mark.parametrize(
    "cmd",
    [
        ["gh", "api", "graphql", "-f", "query={x}"],
        ["gh", "api", "--paginate", "repos/o/r/issues"],
        ["gh", "api", "-X", "POST", "repos/o/r/issues"],
        ["gh", "api", "rate_limit"],
        ["gh", "pr", "view", "7"],
        ["git", "rev-parse", "HEAD"],
    ],
)
def test_only_single_page_rest_reads_are_conditional(cmd: list[str]) -> None:
    server = Server((0, "plain"), (0, "plain"))
    reads = gc.ConditionalReads(server)

    assert reads(cmd) == (0, "plain")
    assert reads(cmd) == (0, "plain")
    assert server.calls == [cmd, cmd]


def test_output_without_a_status_line_passes_through_uncached() -> None:
    server = Server((0, "queued\n"), (0, "queued\n"))
    reads = gc.ConditionalReads(server)

    assert reads(READ) == (0, "queued\n")
    assert reads(READ) == (0, "queued\n")
    assert "-H" not in server.calls[1]
