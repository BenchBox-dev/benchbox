from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from benchbox.cli.main import cli
from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.platforms.base.adapter import PlatformAdapter
from tests.utilities.owned_cli_state import owned_cli_state

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _captured_queries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, benchmark: str, *args: str):
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    with owned_cli_state():
        cli.main(
            [
                "run",
                "--platform",
                platform,
                "--benchmark",
                benchmark,
                "--scale",
                "0.01",
                "--phases",
                "generate,load,power",
                "--capture-plans",
                "--non-interactive",
                *args,
            ],
            standalone_mode=False,
        )
    companions = list(tmp_path.rglob("*.plans.json"))
    assert len(companions) == 1
    return {re.split("[#:]", key)[0] for key in json.loads(companions[0].read_text(encoding="utf-8"))["queries"]}


def test_query_scope_reaches_every_sql_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    applied: list[dict[str, Any]] = []
    apply = PlatformAdapter._apply_run_plan_flags

    def record(self, run_config):
        applied.append(dict(run_config))
        return apply(self, run_config)

    monkeypatch.setattr(PlatformAdapter, "_apply_run_plan_flags", record)
    captured = _captured_queries(
        tmp_path, monkeypatch, "duckdb", "tpch", "--analyze-plans", "--plan-config", "queries:Q5"
    )
    monkeypatch.undo()

    assert captured == {"Q5"}
    checked = set()
    for entry in PLATFORM_MANIFEST:
        if entry.adapter is None:
            continue
        adapter_class = getattr(importlib.import_module(entry.adapter.module), entry.adapter.class_name)
        if adapter_class.get_query_plan_parser is PlatformAdapter.get_query_plan_parser:
            continue
        adapter = adapter_class.__new__(adapter_class)
        for name in ("capture_plans", "show_query_plans", "analyze_plans", "strict_plan_capture"):
            setattr(adapter, name, False)
        adapter.normalize_plan_literals = False
        adapter.plan_capture_timeout_seconds = 30
        adapter.plan_capture_scope = "all"
        adapter.plan_query_filter = None
        adapter._apply_run_plan_flags(applied[-1])
        selected = {query for query in ("1", "5", "Q5", "22") if adapter._plan_query_selected(query)}
        assert selected == {"5", "Q5"}, entry.key
        checked.add(entry.key)
    assert {"duckdb", "sqlite", "postgresql", "citus", "trino", "snowflake"} <= checked


def test_query_scope_limits_sqlite_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _captured_queries(tmp_path, monkeypatch, "sqlite", "ssb", "--plan-config", "queries:Q1.1")

    assert captured == {"Q1.1"}
