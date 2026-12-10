#!/usr/bin/env python3

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_transient

Runner = Callable[[list[str]], tuple[int, str]]

_STATUS_LINE = re.compile(r"HTTP/\S+ (\d{3})")
_ETAG_LINE = re.compile(r"^etag:[ \t]*(\S.*?)[ \t]*$", re.IGNORECASE | re.MULTILINE)
_HEADER_END = re.compile(r"\r?\n\r?\n")
UNCACHED_ENDPOINTS = ("rate_limit",)
NOT_MODIFIED = 304


class Response(NamedTuple):
    status: int
    etag: str | None
    body: str


def parse_response(output: str) -> Response | None:
    status = _STATUS_LINE.match(output)
    if status is None:
        return None
    end = _HEADER_END.search(output)
    headers, body = (output[: end.start()], output[end.end() :]) if end else (output, "")
    etag = _ETAG_LINE.search(headers)
    return Response(int(status.group(1)), etag.group(1) if etag else None, body)


def _cacheable(cmd: list[str]) -> bool:
    if cmd[:2] != ["gh", "api"] or not gh_transient.retryable_read(cmd) or "graphql" in cmd:
        return False
    if any(arg in {"--paginate", "-i", "--include"} for arg in cmd):
        return False
    return not any(arg.split("?", 1)[0].rsplit("/", 1)[-1] in UNCACHED_ENDPOINTS for arg in cmd[2:])


class ConditionalReads:
    def __init__(self, run: Runner) -> None:
        self._run = run
        self._cache: dict[tuple[str, ...], tuple[str, str]] = {}

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        code, out, _ = self._read(cmd)
        return code, out

    def unchanged(self, cmd: list[str]) -> bool:
        code, _, reused = self._read(cmd)
        return code == 0 and reused

    def _read(self, cmd: list[str]) -> tuple[int, str, bool]:
        if not _cacheable(cmd):
            code, out = self._run(cmd)
            return code, out, False
        key = tuple(cmd)
        cached = self._cache.get(key)
        sent = ["gh", "api", "-i"]
        if cached is not None:
            sent += ["-H", f"If-None-Match: {cached[0]}"]
        code, out = self._run(sent + cmd[2:])
        response = parse_response(out)
        if response is None:
            return code, out, False
        if response.status == NOT_MODIFIED and cached is not None:
            return 0, cached[1], True
        if 200 <= response.status < 300 and code == 0:
            if response.etag is not None:
                self._cache[key] = (response.etag, response.body)
            else:
                self._cache.pop(key, None)
            return 0, response.body, False
        self._cache.pop(key, None)
        return code or 1, out, False
