from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.deployment import DEPLOYMENT_SELECTOR_OPTION
from benchbox.core.schemas import DatabaseConfig
from benchbox.platforms.clickhouse import ClickHouseAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.utils.output_path import normalize_output_root
from tests.utilities.optional_engines import chdb_skip_reason, chdb_usable

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def shared_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "shared_runs"
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(root))
    return root


def _duckdb_database_path(orchestrator: BenchmarkOrchestrator, **database_fields: str) -> Path:
    database_config = DatabaseConfig(type="duckdb", name="duckdb", **database_fields)
    platform_config = orchestrator._get_platform_config(database_config, None, benchmark_name="ssb", scale_factor=0.01)
    return Path(DuckDBAdapter.from_config(platform_config).database_path)


def test_a_run_without_output_keeps_using_the_shared_database_root(tmp_path: Path, shared_root: Path) -> None:
    database_path = _duckdb_database_path(BenchmarkOrchestrator(base_dir=str(tmp_path)))

    assert database_path.is_relative_to(shared_root / "databases")


def test_a_run_with_local_output_keeps_its_database_under_that_output(tmp_path: Path, shared_root: Path) -> None:
    orchestrator = BenchmarkOrchestrator(base_dir=str(tmp_path))
    output = normalize_output_root(str(tmp_path / "my_run"), "ssb", 0.01)
    assert output is not None
    orchestrator.set_custom_output_dir(output)

    database_path = _duckdb_database_path(orchestrator)

    assert database_path.is_relative_to(Path(output) / "databases")
    assert not database_path.is_relative_to(shared_root)


@pytest.mark.usefixtures("shared_root")
def test_an_explicit_database_path_still_wins_over_output(tmp_path: Path) -> None:
    orchestrator = BenchmarkOrchestrator(base_dir=str(tmp_path))
    orchestrator.set_custom_output_dir(str(tmp_path / "my_run"))
    explicit = tmp_path / "chosen.duckdb"

    database_path = _duckdb_database_path(orchestrator, database_path=str(explicit))

    assert database_path == explicit


@pytest.mark.usefixtures("shared_root")
def test_a_cloud_output_does_not_redirect_local_databases(tmp_path: Path) -> None:
    orchestrator = BenchmarkOrchestrator(base_dir=str(tmp_path))
    orchestrator.set_custom_output_dir("s3://bucket/benchbox")

    platform_config = orchestrator._get_platform_config(
        DatabaseConfig(type="duckdb", name="duckdb"), None, benchmark_name="ssb", scale_factor=0.01
    )

    assert "output_dir" not in platform_config


@pytest.mark.skipif(not chdb_usable(), reason=chdb_skip_reason() or "chDB is usable")
@pytest.mark.parametrize("with_output", [False, True], ids=["shared-root", "explicit-output"])
def test_chdb_local_follows_the_same_database_location_rule(
    tmp_path: Path, shared_root: Path, with_output: bool
) -> None:
    orchestrator = BenchmarkOrchestrator(base_dir=str(tmp_path))
    output = tmp_path / "my_run" / "ssb_sf001"
    if with_output:
        orchestrator.set_custom_output_dir(str(output))
    database_config = DatabaseConfig(
        type="clickhouse", name="clickhouse", options={DEPLOYMENT_SELECTOR_OPTION: "local"}
    )
    platform_config = orchestrator._get_platform_config(database_config, None, benchmark_name="ssb", scale_factor=0.01)

    database_path = Path(ClickHouseAdapter.from_config(platform_config).database_path)

    expected_root = output / "databases" if with_output else shared_root / "databases"
    assert database_path.is_relative_to(expected_root)
    assert database_path.suffix == ".chdb"
