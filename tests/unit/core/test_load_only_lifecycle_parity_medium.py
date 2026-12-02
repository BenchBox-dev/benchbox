from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.runner.runner import ValidationOptions, _execute_load_only_mode
from tests.unit.core.test_load_only_lifecycle_parity import (
    _benchmark_config,
    _duckdb_adapter,
    _seed_parquet,
    _StubBenchmark,
    _tuned_sort_config,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _ledger_statements(adapter) -> list[tuple[str, str | None, str]]:
    return sorted(
        (statement.phase, statement.mechanism, statement.statement)
        for statement in adapter._applied_tuning_ledger.statements
        if statement.status == "executed"
    )


class TestLoadOnlyLifecycleParity:
    @pytest.fixture(autouse=True)
    def _require_duckdb(self):
        pytest.importorskip("duckdb")

    def test_load_only_tuned_run_matches_full_run_ledger(self, tmp_path: Path) -> None:
        from benchbox.core.results.schema import build_tuning_payload

        _seed_parquet(tmp_path / "data")
        config = _tuned_sort_config()

        full_adapter = _duckdb_adapter(tmp_path / "full.duckdb", config)
        full_benchmark = _StubBenchmark(tmp_path / "data")
        full_adapter._start_applied_tuning_ledger()
        full_connection = full_adapter.create_connection()
        try:
            full_adapter._setup_fresh_database_phases(full_benchmark, full_connection, config)
            full_adapter._fold_layout_operations_into_ledger()
            full_adapter._reconcile_requested_tuning(config)
        finally:
            full_connection.close()

        load_adapter = _duckdb_adapter(tmp_path / "load.duckdb", config)
        load_benchmark = _StubBenchmark(tmp_path / "data")
        result, _postload = _execute_load_only_mode(
            benchmark=load_benchmark,
            benchmark_config=_benchmark_config(),
            adapter=load_adapter,
            platform_config={},
            validation_opts=ValidationOptions(),
            table_mode="native",
        )

        assert _ledger_statements(load_adapter) == _ledger_statements(full_adapter)
        assert result.tunings_applied is not None
        assert result.applied_tuning_ledger is not None
        payload = build_tuning_payload(result)
        assert payload is not None
