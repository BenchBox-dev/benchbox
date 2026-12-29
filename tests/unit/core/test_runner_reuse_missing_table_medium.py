from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.data_generation]


@pytest.mark.parametrize("no_regenerate", [False, True], ids=["regenerated", "refused"])
def test_a_manifest_that_lacks_a_table_is_not_loaded(tmp_path: Path, no_regenerate: bool) -> None:
    wheel = pytest.importorskip("benchbox_datagen")

    def run(**extra):
        config = BenchmarkConfig(
            name="tpch",
            display_name="TPC-H",
            scale_factor=0.01,
            options={"datagen_backend": "native", "datagen_backend_version": wheel.__version__, **extra},
        )
        benchmark = get_benchmark_instance(
            config, benchmark_class=get_core_benchmark_class("tpch"), output_dir=tmp_path
        )
        return benchmark, _ensure_data_generated(benchmark, config)

    run()
    path = tmp_path / MANIFEST_FILENAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["tables"]["region"]
    path.write_text(json.dumps(manifest), encoding="utf-8")

    if no_regenerate:
        with pytest.raises(RuntimeError, match="no_regenerate is set"):
            run(no_regenerate=True)
    else:
        unlisted = tmp_path / "region.tbl"
        contents = unlisted.read_bytes()
        with pytest.raises(DatagenBackendError, match="region.tbl"):
            run()
        assert unlisted.read_bytes() == contents
        unlisted.unlink()
        benchmark, (generated, reused) = run()
        assert (generated, reused) == (True, False)
        assert "region" in benchmark.tables
