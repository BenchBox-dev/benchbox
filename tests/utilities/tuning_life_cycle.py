from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager


def assert_tuning_life_cycle(adapter: Any, connection: Any, *, keeps_other_benchmarks: bool = True) -> None:
    settings = UnifiedTuningConfiguration()
    adapter.tuning_enabled = True
    adapter.unified_tuning_configuration = settings
    manager = TuningMetadataManager(adapter, connection=connection)

    def use(table: str) -> None:
        adapter.benchmark_instance = SimpleNamespace(
            name=table, _name=table, scale_factor=1.0, get_schema=lambda: {table: {}}
        )

    def errors() -> list[str]:
        return manager.validate_unified_tunings(settings).errors

    use("life_cycle_orders")
    assert adapter.ensure_tuned_run_marker(connection) is True
    assert errors() != [], "a tuned run that stopped before saving must not be reused"
    assert manager.tuned_records_apply_to_this_benchmark() is True

    assert adapter.save_tuning_metadata(connection) is True
    assert errors() == [], "the same tuned run must reuse the database"
    assert manager.tuned_records_apply_to_this_benchmark() is True, "an untuned run must be refused"

    use("life_cycle_sales")
    assert errors() != [], "another benchmark's settings must not count"
    assert manager.tuned_records_apply_to_this_benchmark() is False, "another untuned benchmark must not be refused"

    if not keeps_other_benchmarks:
        return
    assert adapter.ensure_tuned_run_marker(connection) is True
    assert adapter.save_tuning_metadata(connection) is True
    assert errors() == []

    use("life_cycle_orders")
    assert errors() == []
    assert manager.tuned_records_apply_to_this_benchmark() is True
