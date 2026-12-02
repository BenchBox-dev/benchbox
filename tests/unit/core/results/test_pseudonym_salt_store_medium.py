from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchbox.core.results import anonymization
from benchbox.core.results.anonymization import (
    PUBLIC_PSEUDONYM_SALT_ENV,
    public_pseudonym_salt_path,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def _no_env_salt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PUBLIC_PSEUDONYM_SALT_ENV, raising=False)


@pytest.fixture(autouse=True)
def _no_read_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anonymization, "_SALT_READ_DELAY_SECONDS", 0)


_RACE_SCRIPT = (
    "import hashlib\n"
    "from benchbox.core.results.anonymization import ensure_public_pseudonym_salt\n"
    "value, created = ensure_public_pseudonym_salt()\n"
    "print(hashlib.sha256(value.encode()).hexdigest(), int(created))\n"
)


def test_concurrent_generation_converges_on_one_value() -> None:
    environment = {key: value for key, value in os.environ.items() if key != PUBLIC_PSEUDONYM_SALT_ENV}
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _RACE_SCRIPT],
            cwd=REPO_ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(6)
    ]
    outputs = [process.communicate(timeout=120) for process in processes]
    assert all(process.returncode == 0 for process in processes), [err for _, err in outputs]
    rows = [out.split() for out, _ in outputs]
    stored = public_pseudonym_salt_path().read_text(encoding="utf-8").strip()
    assert {row[0] for row in rows} == {hashlib.sha256(stored.encode()).hexdigest()}
    assert sum(int(row[1]) for row in rows) == 1
