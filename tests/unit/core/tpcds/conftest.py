from __future__ import annotations

import pytest

from benchbox.core.tpcds import maintenance_test


@pytest.fixture(autouse=True)
def refresh_marker_calls(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    monkeypatch.setattr(maintenance_test, "record_refresh_applied", calls.append)
    return calls
