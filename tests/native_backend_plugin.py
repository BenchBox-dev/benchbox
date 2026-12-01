from __future__ import annotations

import pytest

from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import DatagenBackendBinding


@pytest.fixture(autouse=True)
def _bind_native_datagen_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DatagenBackendBinding, "datagen_binding", BoundDatagenBackend("native", None))
