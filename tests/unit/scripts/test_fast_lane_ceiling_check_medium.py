from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit.scripts.test_fast_lane_ceiling_check import _FORBIDDEN, _planted_project, _policy, mod

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_single_real_collection_finds_planted_violations_in_deselected_tests(tmp_path: Path) -> None:
    project = _planted_project(
        tmp_path,
        {
            "test_planted.py": (
                "import pytest\n"
                "@pytest.mark.fast\n@pytest.mark.stress\ndef test_fast_stress(): pass\n"
                "@pytest.mark.fast\n@pytest.mark.resource_heavy\ndef test_fast_heavy(): pass\n"
                "@pytest.mark.fast\n@pytest.mark.live_integration\ndef test_fast_live(): pass\n"
                "@pytest.mark.slow\n@pytest.mark.stress\ndef test_slow_stress(): pass\n"
                "@pytest.mark.fast\ndef test_fast_clean(): pass\n"
            )
        },
    )
    manifest = tmp_path / "out" / "manifest.json"
    mod._collect_manifest(project, manifest)

    recorded = {item["id"]: item for item in json.loads(manifest.read_text(encoding="utf-8"))["items"]}
    assert len(recorded) == 5
    assert recorded["test_planted.py::test_fast_stress"]["markers"] == ["fast", "stress"]
    assert recorded["test_planted.py::test_fast_clean"]["markers"] == ["fast"]

    violations = mod._check_fast_lane_policy(project, _policy(forbidden_marker_expressions=_FORBIDDEN))
    assert violations == [
        "fast lane unexpectedly includes 1 test(s) matching 'fast and resource_heavy'",
        "fast lane unexpectedly includes 1 test(s) matching 'fast and stress'",
        "fast lane unexpectedly includes 1 test(s) matching 'fast and live_integration'",
    ]
