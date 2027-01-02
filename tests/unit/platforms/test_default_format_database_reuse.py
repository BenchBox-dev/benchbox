from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.exceptions import FileLayoutMismatchError
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.motherduck import MotherDuckAdapter

pytest.importorskip("benchbox_datagen")
duckdb = pytest.importorskip("duckdb")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _LocalMotherDuck(MotherDuckAdapter):
    def __init__(self, database_file: Path, reused: bool):
        super().__init__(token="token")
        self.database_file, self.reused = database_file, reused

    def create_connection(self, **connection_config):
        self.connection = self.connection or duckdb.connect(str(self.database_file))
        self.database_was_reused = self.reused
        return self.connection


def _run(root: Path, *, reused: bool, load: bool = False, **options):
    config = BenchmarkConfig(name="tpch", display_name="tpch", scale_factor=0.01, queries=["6"], options=options)
    config.test_execution_type = "power"
    return run_benchmark_lifecycle(
        config,
        DatabaseConfig(type="motherduck", name="motherduck"),
        None,
        platform_adapter=_LocalMotherDuck(root / "database.duckdb", reused),
        benchmark_instance=get_benchmark_instance(config, None),
        phases=LifecyclePhases(generate=True, load=load, execute=True),
        output_root=str(root / "tpch_sf001"),
        enable_resource_monitoring=False,
    )


def _record_layout(root: Path, identity: str | None) -> None:
    with duckdb.connect(str(root / "database.duckdb")) as connection:
        if identity is None:
            connection.execute("DELETE FROM benchbox_tuning_metadata")
        else:
            adapter = _LocalMotherDuck(root / "database.duckdb", reused=True)
            adapter.benchmark_instance = get_benchmark_instance(
                BenchmarkConfig(name="tpch", display_name="tpch", scale_factor=0.01), None
            )
            assert TuningMetadataManager(adapter, connection=connection).write_load_layout(identity)


@pytest.fixture
def loaded(tmp_path):
    assert _run(tmp_path, reused=False).successful_queries > 0
    return tmp_path


@pytest.mark.parametrize("load", [False, True], ids=["query_only", "load_and_power"])
@pytest.mark.parametrize("identity", ["layout-of-a-text-load", None], ids=["text", "unrecorded"])
def test_a_run_without_a_format_reuses_a_database_it_cannot_verify(loaded, identity, load, caplog):
    _record_layout(loaded, identity)

    result = _run(loaded, reused=True, load=load)

    assert result.successful_queries > 0 and result.failed_queries == 0
    assert result.execution_metadata["run_config"]["table_format"] is None
    assert ("loaded from different files" in caplog.text) is (identity is not None)


@pytest.mark.parametrize("load", [False, True], ids=["query_only", "load_and_power"])
def test_a_run_without_a_format_reports_parquet_for_a_database_recorded_as_parquet(loaded, load):
    result = _run(loaded, reused=True, load=load)

    assert result.successful_queries > 0
    assert result.execution_metadata["run_config"]["table_format"] == "parquet"


def test_a_named_format_is_still_checked_against_the_database(loaded):
    _record_layout(loaded, "layout-of-a-text-load")

    with pytest.raises(FileLayoutMismatchError):
        _run(loaded, reused=True, table_format="parquet")
