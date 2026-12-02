from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "_project" / "scripts" / "fast_lane_ceiling_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("_fast_lane_ceiling_check", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def _policy(**overrides):
    policy = {"enabled": True}
    policy.update(overrides)
    return policy


_FORBIDDEN = ["resource_heavy", "stress", "live_integration"]


def _planted_project(root: Path, files: dict[str, str], addopts: str = '-m "not stress"') -> Path:
    (root / "pytest.ini").write_text(
        "[pytest]\n"
        f"addopts = --strict-markers --strict-config {addopts}\n"
        "markers =\n    fast: f\n    slow: s\n    stress: st\n    resource_heavy: r\n    live_integration: l\n",
        encoding="utf-8",
    )
    for name, body in files.items():
        (root / name).write_text(body, encoding="utf-8")
    return root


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
