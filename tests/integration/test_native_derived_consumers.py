from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.core.datavault.benchmark import DataVaultBenchmark
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from tests.native_backend_plugin import _bind_native_datagen_backend

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.data_generation,
]

_ = _bind_native_datagen_backend


def _backends(directory: Path) -> set[str]:
    return {
        json.loads(path.read_text(encoding="utf-8")).get("generator_backend")
        for path in directory.rglob("_datagen_manifest.json")
    }


def test_read_primitives_generates_its_tpch_data_through_the_native_backend(tmp_path: Path) -> None:
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.generate_data(["region", "nation"])
    assert _backends(tmp_path) == {NATIVE_BACKEND_NAME}


def test_datavault_generates_its_tpch_data_through_the_native_backend(tmp_path: Path) -> None:
    benchmark = DataVaultBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.generate_data()
    assert _backends(tmp_path) == {NATIVE_BACKEND_NAME}
