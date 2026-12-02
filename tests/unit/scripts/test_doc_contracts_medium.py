from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.scripts.test_doc_contracts import ROOT, doc_contracts

pytest.importorskip("mcp", reason="MCP SDK not installed. Install with: uv add benchbox --extra mcp")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        not (ROOT / "_project/design/api-public-symbols.json").exists(),
        reason="the documentation contract tooling needs the development tree (release tree)",
    ),
]


def test_write_contracts_round_trips_to_the_rendered_text(tmp_path: Path) -> None:
    written = doc_contracts.write_contracts(tmp_path / "nested" / "doc-contracts.json")
    assert written.read_text(encoding="utf-8") == doc_contracts.render_contracts()


def test_check_flag_passes_for_the_live_tree(capsys: pytest.CaptureFixture[str]) -> None:
    assert doc_contracts.main(["--check"]) == 0
    assert "deterministic, schema-valid" in capsys.readouterr().out
