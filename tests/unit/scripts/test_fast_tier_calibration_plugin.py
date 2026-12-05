from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("workers", [0, 2])
def test_plugin_records_one_collection_time_per_collecting_process(tmp_path: Path, workers: int) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_sample.py").write_text("def test_one():\n    pass\n", encoding="utf-8")
    timing = tmp_path / "timing" / "collection.jsonl"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(suite),
        "-p",
        "scripts.fast_tier_calibration",
        "--collection-timing",
        str(timing),
        "-n",
        str(workers),
        "-q",
        "--rootdir",
        str(suite),
        "-c",
        os.devnull,
    ]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    lines = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == (workers or 1)
    assert {line["process"] for line in lines} == ({"main"} if workers == 0 else {"gw0", "gw1"})
    assert all(line["seconds"] >= 0 for line in lines)


def test_loading_the_plugin_does_not_import_benchbox() -> None:
    probe = "import sys; import scripts.fast_tier_calibration; sys.exit(int('benchbox' in sys.modules))"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("workers", [0, 2])
def test_plugin_writes_collected_and_deselected_ids_once(tmp_path: Path, workers: int) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_sample.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.fast\ndef test_a():\n    pass\n\n"
        "@pytest.mark.fast\n@pytest.mark.slow\ndef test_b():\n    pass\n\n"
        "def test_c():\n    pass\n\n"
        "@pytest.mark.fast\n@pytest.mark.parametrize('x', [1, 2])\ndef test_d(x):\n    pass\n",
        encoding="utf-8",
    )
    head_ids = tmp_path / "out" / "head-ids.json"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(suite),
        "-m",
        "fast and not slow",
        "-p",
        "scripts.fast_tier_calibration",
        "--head-ids",
        str(head_ids),
        "-n",
        str(workers),
        "-q",
        "--rootdir",
        str(suite),
        "-c",
        os.devnull,
    ]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(head_ids.read_text(encoding="utf-8"))
    assert payload["collected"] == ["test_sample.py::test_a", "test_sample.py::test_d[1]", "test_sample.py::test_d[2]"]
    assert payload["deselected"] == ["test_sample.py::test_b", "test_sample.py::test_c"]
    assert not list(head_ids.parent.glob("*.tmp"))


@pytest.mark.parametrize("workers", [0, 2])
def test_plugin_writes_phases_with_test_phases_and_non_function_fixtures(tmp_path: Path, workers: int) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_sample.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture(scope='module')\ndef shared():\n    return 1\n\n"
        "@pytest.fixture\ndef local():\n    return 2\n\n"
        "def test_a(shared, local):\n    pass\n\n"
        "def test_b(shared):\n    pass\n",
        encoding="utf-8",
    )
    phases = tmp_path / "out" / "phases.jsonl"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(suite),
        "-p",
        "scripts.fast_tier_calibration",
        "--phases",
        str(phases),
        "-n",
        str(workers),
        "-q",
        "--rootdir",
        str(suite),
        "-c",
        os.devnull,
    ]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    records = [json.loads(line) for line in phases.read_text(encoding="utf-8").splitlines()]
    tests = {record["nodeid"]: record for record in records if record["kind"] == "test"}
    fixtures = [record for record in records if record["kind"] == "fixture"]
    assert set(tests) == {"test_sample.py::test_a", "test_sample.py::test_b"}
    assert all(record["setup"] >= 0 and record["call"] >= 0 and record["teardown"] >= 0 for record in tests.values())
    assert {record["worker"] for record in tests.values()} <= ({"main"} if workers == 0 else {"gw0", "gw1"})
    assert {record["name"] for record in fixtures} == {"shared"}
    assert {record["location"] for record in fixtures} == {"test_sample.py:3"}
    assert {record["scope"] for record in fixtures} == {"module"}
    assert all(record["test"].startswith("test_sample.py::test_") and record["seconds"] >= 0 for record in fixtures)
    assert not list(phases.parent.glob("*.tmp"))


def test_wrapped_fixture_is_located_at_its_own_definition(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "helpers.py").write_text(
        "import functools\n\ndef wrap(fn):\n    @functools.wraps(fn)\n    def inner(*args, **kwargs):\n"
        "        return fn(*args, **kwargs)\n    return inner\n",
        encoding="utf-8",
    )
    (suite / "test_sample.py").write_text(
        "import pytest\nfrom helpers import wrap\n\n"
        "@pytest.fixture(scope='module')\n@wrap\ndef shared():\n    return 1\n\n"
        "def test_a(shared):\n    pass\n",
        encoding="utf-8",
    )
    phases = tmp_path / "phases.jsonl"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(suite),
        "-p",
        "scripts.fast_tier_calibration",
        "--phases",
        str(phases),
        "-n",
        "0",
        "-q",
        "--rootdir",
        str(suite),
        "-c",
        os.devnull,
    ]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    records = [json.loads(line) for line in phases.read_text(encoding="utf-8").splitlines()]
    fixtures = [record for record in records if record["kind"] == "fixture"]
    assert [record["location"] for record in fixtures] == ["test_sample.py:4"]


def test_nested_fixture_setup_is_recorded_exclusively(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_sample.py").write_text(
        "import time\nimport pytest\n\n"
        "@pytest.fixture(scope='module')\ndef inner():\n    time.sleep(0.3)\n\n"
        "@pytest.fixture(scope='module')\ndef outer(inner):\n    time.sleep(0.2)\n\n"
        "def test_a(outer):\n    pass\n",
        encoding="utf-8",
    )
    phases = tmp_path / "phases.jsonl"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(suite),
        "-p",
        "scripts.fast_tier_calibration",
        "--phases",
        str(phases),
        "-n",
        "0",
        "-q",
        "--rootdir",
        str(suite),
        "-c",
        os.devnull,
    ]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    records = [json.loads(line) for line in phases.read_text(encoding="utf-8").splitlines()]
    seconds = {record["name"]: record["seconds"] for record in records if record["kind"] == "fixture"}
    assert seconds["inner"] == pytest.approx(0.3, abs=0.1)
    assert seconds["outer"] == pytest.approx(0.2, abs=0.1)
