from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp", reason="MCP SDK not installed. Install with: uv add benchbox --extra mcp")

ROOT = Path(__file__).resolve().parents[3]

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        not (ROOT / "_project/design/api-public-symbols.json").exists(),
        reason="the documentation contract tooling needs the development tree (release tree)",
    ),
]


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


doc_contracts = _load("doc_contracts")


def test_write_contracts_round_trips_to_the_rendered_text(tmp_path: Path) -> None:
    written = doc_contracts.write_contracts(tmp_path / "nested" / "doc-contracts.json")
    assert written.read_text(encoding="utf-8") == doc_contracts.render_contracts()


def test_check_flag_passes_for_the_live_tree(capsys: pytest.CaptureFixture[str]) -> None:
    assert doc_contracts.main(["--check"]) == 0
    assert "deterministic, schema-valid" in capsys.readouterr().out
