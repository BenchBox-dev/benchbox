from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from benchbox.cli.main import cli
from tests.utilities.owned_cli_state import owned_cli_state

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope_args: list[str]) -> dict[str, int]:
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    with owned_cli_state():
        cli.main(
            [
                "run",
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--scale",
                "0.01",
                "--phases",
                "generate,load,power,throughput",
                "--streams",
                "2",
                "--queries",
                "1,6",
                "--capture-plans",
                "--no-analyze-plans",
                "--non-interactive",
                *scope_args,
            ],
            standalone_mode=False,
        )
    companions = list(tmp_path.rglob("*.plans.json"))
    assert len(companions) == 1
    queries = json.loads(companions[0].read_text(encoding="utf-8"))["queries"]
    return dict(Counter(key.rpartition(":")[2] for key in queries))


def test_power_scope_captures_nothing_in_throughput_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    counts = _run(tmp_path, monkeypatch, ["--plan-config", "scope:power"])

    assert counts == {"power": 2}


def test_default_scope_still_captures_throughput_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    counts = _run(tmp_path, monkeypatch, [])

    assert counts["power"] == 2
    assert counts["throughput"] > 0
