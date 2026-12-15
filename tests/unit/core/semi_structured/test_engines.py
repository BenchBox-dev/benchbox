from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.semi_structured import engines
from benchbox.core.semi_structured.engines import engine_version, read_external

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("engine", ["datafusion", "spark"])
@pytest.mark.parametrize(("query_ids", "message"), [(["SS01", "SS20"], "SS20"), (["SS01", "SS01"], "Duplicate")])
def test_external_reader_rejects_invalid_queries_before_opening_files(
    engine: str, query_ids: list[str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        read_external(engine, [Path("missing.parquet")], query_ids, 1)


def test_missing_or_unqualified_datafusion_binding_is_not_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> None:
        raise ModuleNotFoundError(name=name)

    monkeypatch.setattr(engines, "import_module", missing)
    with pytest.raises(RuntimeError, match="Install"):
        engine_version("datafusion")
    monkeypatch.setattr(engines, "import_module", lambda name: object())
    with pytest.raises(RuntimeError, match="Rebuild"):
        engine_version("datafusion")
