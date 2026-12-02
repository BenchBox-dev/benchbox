from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROOT = Path(__file__).resolve().parents[3]

if not (ROOT / "_project/design/api-public-symbols.json").exists():
    pytest.skip("the documentation contract tooling needs the development tree (release tree)", allow_module_level=True)
SPEC = importlib.util.spec_from_file_location(
    "doc_reference_inventory_under_test", ROOT / "scripts" / "doc_reference_inventory.py"
)
assert SPEC is not None and SPEC.loader is not None
inventory = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = inventory
SPEC.loader.exec_module(inventory)


def test_unclassified_references_fail_the_build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rules = {"schema": 1, "extra_targets": [], "rules": []}
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps(rules), encoding="utf-8")
    monkeypatch.setattr(inventory, "RULES_PATH", rules_path)
    committed = json.loads(inventory.INVENTORY_PATH.read_text(encoding="utf-8"))
    referencing = sorted(entry["path"] for entry in committed["files"])
    monkeypatch.setattr(inventory, "tracked_files", lambda: referencing)
    with pytest.raises(ValueError, match="unclassified references"):
        inventory.build_inventory()


def test_committed_inventory_is_current_and_fully_dispositioned() -> None:
    committed = json.loads(inventory.INVENTORY_PATH.read_text(encoding="utf-8"))
    assert inventory.render(inventory.build_inventory()) == inventory.INVENTORY_PATH.read_text(encoding="utf-8")
    assert committed["summary"]["unclassified"] == 0
    assert {entry["disposition"] for entry in committed["files"]} <= set(inventory.DISPOSITIONS)
    assert all(entry["rule"] for entry in committed["files"])
