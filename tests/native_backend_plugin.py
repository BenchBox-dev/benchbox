from __future__ import annotations

import pytest

from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import DatagenBackendBinding

_ORIGINAL = DatagenBackendBinding.datagen_binding


def pytest_configure(config: pytest.Config) -> None:
    DatagenBackendBinding.datagen_binding = BoundDatagenBackend("native", None)


def pytest_unconfigure(config: pytest.Config) -> None:
    DatagenBackendBinding.datagen_binding = _ORIGINAL
