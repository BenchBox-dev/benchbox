from __future__ import annotations

import re

from benchbox.core.results.platform_options import REDACTED_VALUE, is_secret_option_key

_OPENING = r"(?P<value>(?:u&|[a-z])?(?P<opening>(?:\\{0,15}')+|(?:\\{0,15}\")+))"
_SECRET_CLAUSE = (
    r"identified(?:\s+with\s+\w{1,99})?\s+by|"
    r"\w{0,99}(?:password|secret|secret_key|access_key|access_key_id|key_id|api_key|account_key|private_key|"
    r"session_token|sas_token|connection_string|credentials)"
)
_QUOTED_VALUE_HEAD_RE = re.compile(
    r"\b(?:"
    r"(?P<name>[a-z0-9][a-z0-9_.-]{0,99})(?:\s*(?:=>|:=|==?)|[\\'\"`\]]+\s*(?:=>|:=|==?|:))\s*"
    rf"|(?:{_SECRET_CLAUSE})\s+"
    rf"){_OPENING}",
    flags=re.IGNORECASE,
)
_STORAGE_FUNCTION_RE = re.compile(
    r"\b(?:s3|gcs|oss|cosn|iceberg|deltalake|hudi|azureblobstorage)(?:s3|azure|cluster)*\s*\(\s*",
    flags=re.IGNORECASE,
)
_OPENING_RE = re.compile(_OPENING, flags=re.IGNORECASE)
_UNQUOTED_ARGUMENT_RE = re.compile(r"[^,'\"()]*")
_ARGUMENT_SEPARATOR_RE = re.compile(r"\s*,\s*")
_QUOTE_RUNS = {quote: re.compile(rf"(?:\\{{0,15}}{quote})+") for quote in "'\""}
_BACKSLASHES_BEFORE_QUOTE_RE = re.compile(r"(\\*)['\"]")
_AFTER_EMPTY_VALUE = frozenset(" \t\r\n,;)]}'\"\\")


def _quoted_value_end(text: str, opening: re.Match[str]) -> int:
    run = opening["opening"]
    units = _BACKSLASHES_BEFORE_QUOTE_RE.findall(run)
    escape_depth = len(units[0])
    nesting = len(units) & -len(units)
    end = opening.end("opening")
    if len(units) % 2 == 0 and (end == len(text) or text[end] in _AFTER_EMPTY_VALUE):
        return end
    for candidate in _QUOTE_RUNS[run[-1]].finditer(text, end):
        backslash_runs = _BACKSLASHES_BEFORE_QUOTE_RE.findall(candidate[0])
        delimiters = sum(len(backslashes) <= escape_depth for backslashes in backslash_runs)
        if delimiters % (2 * nesting):
            return candidate.end()
    return len(text)


def _redact_named_values(text: str) -> str:
    parts: list[str] = []
    kept = position = 0
    while match := _QUOTED_VALUE_HEAD_RE.search(text, position):
        if match["name"] is not None and not is_secret_option_key(match["name"]):
            position = match.start("opening")
            continue
        parts += (text[kept : match.start("value")], REDACTED_VALUE)
        kept = position = _quoted_value_end(text, match)
    return "".join((*parts, text[kept:]))


def _redact_storage_function_keys(text: str) -> str:
    parts: list[str] = []
    kept = position = 0
    while match := _STORAGE_FUNCTION_RE.search(text, position):
        position = match.end()
        first = True
        while True:
            if opening := _OPENING_RE.match(text, position):
                position = _quoted_value_end(text, opening)
                if not first:
                    parts += (text[kept : opening.start()], REDACTED_VALUE)
                    kept = position
            else:
                position = _UNQUOTED_ARGUMENT_RE.match(text, position).end()
            separator = _ARGUMENT_SEPARATOR_RE.match(text, position)
            if separator is None:
                break
            position = separator.end()
            first = False
    return "".join((*parts, text[kept:]))


def redact_quoted_secrets(text: str) -> str:
    return _redact_storage_function_keys(_redact_named_values(text))
