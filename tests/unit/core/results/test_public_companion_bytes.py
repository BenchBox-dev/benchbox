from __future__ import annotations

import json
from pathlib import Path

import pytest

from _project.scripts.explorer_pipeline.transformer import _public_companion_bytes
from benchbox.core.results import plans_companion
from benchbox.core.results.anonymization import AnonymizationConfig, AnonymizationManager
from benchbox.core.results.plans_companion import PLANS_COMPANION_BYTE_CAP, RAW_EXPLAIN_OMITTED_KEY

pytestmark = [pytest.mark.unit, pytest.mark.fast]

RAW = json.dumps({"name": "EXPLAIN", "children": [{"name": "SCAN"}]}, indent=4) + "\n" + " " * 400


def _write(tmp_path: Path) -> Path:
    bundle = tmp_path / "run.json"
    bundle.write_text("{}", encoding="utf-8")
    queries = {
        f"Q{i}#0:power": {
            "fingerprint": "f",
            "plan": {
                "logical_root": {"operator_type": "scan", "operator_id": "s", "children": []},
                "raw_explain_output": RAW,
            },
        }
        for i in range(1, 6)
    }
    (tmp_path / "run.plans.json").write_text(json.dumps({"queries": queries}, indent=2), encoding="utf-8")
    return bundle


def test_public_plans_bytes_are_compact_and_within_the_cap(tmp_path: Path) -> None:
    anonymizer = AnonymizationManager(AnonymizationConfig())
    published = _public_companion_bytes(_write(tmp_path), ".plans.json", anonymizer)

    assert published is not None
    assert published.count(b"\n") == 1
    assert len(published) <= PLANS_COMPANION_BYTE_CAP
    assert RAW_EXPLAIN_OMITTED_KEY not in json.loads(published)


def test_public_plans_bytes_omit_raw_text_when_the_cap_is_lowered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anonymizer = AnonymizationManager(AnonymizationConfig())
    bundle = _write(tmp_path)
    full = _public_companion_bytes(bundle, ".plans.json", anonymizer)
    assert full is not None
    monkeypatch.setattr(plans_companion, "PLANS_COMPANION_BYTE_CAP", len(full) - 1)

    capped = _public_companion_bytes(bundle, ".plans.json", anonymizer)

    assert capped is not None and len(capped) < len(full)
    payload = json.loads(capped)
    assert payload[RAW_EXPLAIN_OMITTED_KEY] is True
    assert all("raw_explain_output" not in entry["plan"] for entry in payload["queries"].values())
