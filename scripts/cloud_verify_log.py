from __future__ import annotations

import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

SENSITIVE = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|AUTH|AUTHKEY|APIKEY|KEY|GATEWAY_URL)(?:_\d+)?$",
    re.I,
)
CREDENTIAL = re.compile(
    rb"\b(?:bearer|basic)\s+\S+|\b(?:gh[pousr]_|github_pat_|tskey-|sk-)[\w-]+"
    rb"|\b(?:https?|socks5)://\S+|\b[\w.-]+\.ts\.net\b"
    rb"|\b[\w-]*(?:password|passwd|secret|token|api[_-]?key)\b[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.I,
)
MIN_SECRET_LENGTH = 4


def main() -> int:
    values = {
        part
        for name, value in os.environ.items()
        if SENSITIVE.search(name)
        for part in value.splitlines()
        if len(part) >= MIN_SECRET_LENGTH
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
    with (
        open(sys.argv[1], "wb") as log,
        subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as run,
    ):
        assert run.stdout is not None
        for line in run.stdout:
            line = CREDENTIAL.sub(b"<redacted>", line)
            if pattern:
                line = pattern.sub(b"<redacted>", line)
            log.write(line)
        status = run.wait()
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main())
