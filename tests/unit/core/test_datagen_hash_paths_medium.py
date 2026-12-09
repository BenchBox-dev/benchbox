from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import (
    LifecyclePhases,
    run_benchmark_lifecycle,
)
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from benchbox.utils.datagen_version import (
    DATA_GENERATION_VERSION,
    compute_base_constants_hash,
    compute_datagen_identity_hash,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_fresh_duckdb_run_exports_non_null_data_generation_hash(tmp_path: Path) -> None:
    data_dir = tmp_path / "ssb_data"
    db_path = tmp_path / "ssb.duckdb"
    config = BenchmarkConfig(
        name="ssb",
        display_name="SSB",
        scale_factor=0.01,
        queries=["Q1.1"],
        options={"power_iterations": 1, "power_warmup_iterations": 0},
    )
    db_config = DatabaseConfig(type="duckdb", name="duckdb")
    result = run_benchmark_lifecycle(
        benchmark_config=config,
        database_config=db_config,
        system_profile=None,
        platform_config={"database_path": str(db_path), "force_recreate": True},
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        output_root=str(data_dir),
        enable_resource_monitoring=False,
    )
    payload = build_result_payload(result)
    if result.data_generator_backend == NATIVE_BACKEND_NAME:
        assert result.data_generator_backend_version is not None
        expected_hash = compute_datagen_identity_hash(
            "ssb", backend=NATIVE_BACKEND_NAME, backend_version=result.data_generator_backend_version, scale_factor=0.01
        )
    else:
        assert result.data_generator_backend == "legacy"
        expected_hash = compute_base_constants_hash("ssb")
    assert result.data_generation_version == DATA_GENERATION_VERSION
    assert result.data_generation_hash == expected_hash
    assert payload["benchmark"]["data_generation_version"] == DATA_GENERATION_VERSION
    assert payload["benchmark"]["data_generation_hash"] == expected_hash
