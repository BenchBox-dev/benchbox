from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = ROOT / "scripts/site_inputs.py"

spec = importlib.util.spec_from_file_location("site_inputs_test", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
site_inputs = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = site_inputs
spec.loader.exec_module(site_inputs)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_built_doc_contracts_carry_the_path_privacy_contract_and_pass_the_schema(tmp_path: Path) -> None:
    contracts_module = importlib.util.spec_from_file_location(
        "doc_contracts_for_bundle", ROOT / "scripts/doc_contracts.py"
    )
    assert contracts_module is not None and contracts_module.loader is not None
    module = importlib.util.module_from_spec(contracts_module)
    sys.modules[contracts_module.name] = module
    contracts_module.loader.exec_module(module)
    out = module.write_contracts(tmp_path / "doc-contracts.json")
    emitted = json.loads(out.read_text(encoding="utf-8"))
    assert site_inputs.schema_errors(emitted, site_inputs.DOC_CONTRACTS_SCHEMA) == []
    snapshot = json.loads((ROOT / "quality/path-privacy-contract.json").read_text(encoding="utf-8"))
    assert emitted["path_privacy"] == snapshot
    broken = {**emitted, "path_privacy": {**emitted["path_privacy"], "cases": []}}
    assert site_inputs.schema_errors(broken, site_inputs.DOC_CONTRACTS_SCHEMA) != []
    del emitted["path_privacy"]
    assert site_inputs.schema_errors(emitted, site_inputs.DOC_CONTRACTS_SCHEMA) != []
