from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.tpcds import maintenance_test as tpcds_maintenance, refresh_data
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError

pytestmark = [pytest.mark.unit, pytest.mark.fast]

MESSAGE = "TPC-DS refresh sets are not native yet"


def _forbid_dsdgen(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("dsdgen must not run when the native backend is bound")

    monkeypatch.setattr("benchbox.core.tpcds.generator.TPCDSDataGenerator", forbidden)


def test_native_backend_refuses_tpcds_refresh_sets_without_falling_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _forbid_dsdgen(monkeypatch)
    with pytest.raises(DatagenBackendError, match=MESSAGE):
        refresh_data.generate_refresh_sets(0.01, 1, 1, tmp_path / "out", backend=BoundDatagenBackend("native", "0.1.0"))
    assert not (tmp_path / "out").exists()


def test_native_bound_maintenance_test_fails_with_the_refusal_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_dsdgen(monkeypatch)

    class Benchmark:
        datagen_binding = BoundDatagenBackend("native", "0.1.0")

    test = tpcds_maintenance.TPCDSMaintenanceTest(
        benchmark=Benchmark(), connection_factory=lambda: None, scale_factor=0.01
    )
    monkeypatch.setattr(test, "_refuse_enforced_primary_keys", lambda: None)

    result = test.run()

    assert result["success"] is False
    assert any(MESSAGE in error for error in result["errors"])
