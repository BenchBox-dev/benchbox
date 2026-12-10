from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _owned_quiet_output(monkeypatch: pytest.MonkeyPatch) -> None:
    import benchbox.utils.printing as printing

    monkeypatch.setattr(printing, "_QUIET", printing._QUIET)
