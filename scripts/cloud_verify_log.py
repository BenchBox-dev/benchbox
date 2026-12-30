from __future__ import annotations

import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

SENSITIVE = re.compile(
    r"(?:password|passwd|(?:^|_)(?:TOKEN|SECRET|CREDENTIALS?|AUTH|AUTHKEY|APIKEY|KEY|GATEWAY_URL))(?:_\d+)?$",
    re.I,
)
FLAG_NAME = re.compile(r"(?:^|_)(?:AUTH|KEY)(?:_\d+)?$", re.I)
FLAG_VALUES = frozenset({"true", "false", "none", "null"})
URL_USERINFO = re.compile(rb"(\b[a-z][a-z0-9+.-]*://)[^/\s@?#\[\]]+@", re.I)
CREDENTIAL = re.compile(
    rb"\b(?:bearer|basic)[ \t]+\S+|\b(?:gh[pousr]_|github_pat_|tskey-|sk-)[\w-]+"
    rb"|\b[\w.-]+\.ts\.net\b"
    rb"|\b[\w-]*(?:password|passwd|secret|token|api[_-]?key)\b[\"']?[ \t]*(?:=|:(?!:))[ \t]*"
    rb"(?:(?:bearer|basic)[ \t]+)?(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s\]&,]+)",
    re.I,
)
REDACTED = b"<redacted>"
MIN_SECRET_LENGTH = 4


def main() -> int:
    values = {
        part
        for name, value in os.environ.items()
        if SENSITIVE.search(name)
        for part in value.splitlines()
        if len(part) >= MIN_SECRET_LENGTH and not (part.lower() in FLAG_VALUES and FLAG_NAME.search(name))
    }
    host = urlsplit(os.environ.get("REVIEW_GATEWAY_URL", "")).hostname
    if host:
        values.add(host)
    secrets = []
    for value in sorted(values, key=len, reverse=True):
        literal = re.escape(os.fsencode(value))
        if len(value) < 8:
            literal = rb"(?<!\w)" + literal + rb"(?!\w)"
        secrets.append(literal)
    pattern = re.compile(b"|".join(secrets)) if secrets else None
    with os.fdopen(os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as log:
        os.fchmod(log.fileno(), 0o600)
        with subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as run:
            assert run.stdout is not None
            for line in run.stdout:
                if pattern:
                    line = pattern.sub(REDACTED, line)
                line = URL_USERINFO.sub(rb"\1<redacted>@", line)
                log.write(CREDENTIAL.sub(REDACTED, line))
            status = run.wait()
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main())
