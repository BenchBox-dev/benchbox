from __future__ import annotations

import os
from pathlib import Path

import pytest

from benchbox.cli.commands import run as run_module
from benchbox.cli.main import cli
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import (
    LifecyclePhases,
    run_benchmark_lifecycle,
)
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, resolve_datagen_backend
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_version import (
    DATA_GENERATION_VERSION,
    compute_datagen_identity_hash,
)
from tests.utilities.owned_cli_state import owned_cli_state

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _presort_dry_run(output_dir: Path) -> None:
    cli.main(
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--presort",
            "parquet-sorted",
            "--dry-run",
            str(output_dir),
            "--non-interactive",
        ],
        standalone_mode=False,
    )


@pytest.mark.parametrize("after_presort_dry_run", [False, True], ids=["fresh-process", "after-presort-dry-run"])
def test_fresh_duckdb_run_exports_non_null_data_generation_hash(
    tmp_path: Path, monkeypatch, after_presort_dry_run: bool
) -> None:
    monkeypatch.delenv(run_module.DATA_ORGANIZATION_ENV, raising=False)
    config = BenchmarkConfig(
        name="ssb",
        display_name="SSB",
        scale_factor=0.01,
        queries=["Q1.1"],
        options={"power_iterations": 1, "power_warmup_iterations": 0},
    )
    with owned_cli_state():
        if after_presort_dry_run:
            _presort_dry_run(tmp_path / "dry_run")
            assert run_module.DATA_ORGANIZATION_ENV not in os.environ
        selection = resolve_datagen_backend("ssb", requested=None, scale_factor=0.01)
        result = run_benchmark_lifecycle(
            benchmark_config=config,
            database_config=DatabaseConfig(type="duckdb", name="duckdb"),
            system_profile=None,
            platform_config={"database_path": str(tmp_path / "ssb.duckdb"), "force_recreate": True},
            phases=LifecyclePhases(generate=True, load=True, execute=True),
            output_root=str(tmp_path / "ssb_data"),
            enable_resource_monitoring=False,
        )
    assert selection.backend == "native"
    payload = build_result_payload(result)
    expected_hash = compute_datagen_identity_hash(
        "ssb",
        backend=NATIVE_BACKEND_NAME,
        backend_version=selection.backend_version,
        scale_factor=0.01,
        output_stamp=registry_output_stamp("ssb", 0.01, selection.backend_version),
    )
    assert result.data_generator_backend == NATIVE_BACKEND_NAME
    assert result.data_generator_backend_version == selection.backend_version
    assert result.data_generation_version == DATA_GENERATION_VERSION
    assert result.data_generation_hash == expected_hash
    assert payload["benchmark"]["data_generation_version"] == DATA_GENERATION_VERSION
    assert payload["benchmark"]["data_generation_hash"] == expected_hash
