from __future__ import annotations

import pytest


@pytest.fixture
def fresh_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.core.cost.calculator.get_pricing_age_days", lambda table=None: 1)
