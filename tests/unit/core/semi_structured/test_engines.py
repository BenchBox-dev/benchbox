from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.semi_structured import engines
from benchbox.core.semi_structured.engines import engine_version, query_gaps, read_external
from benchbox.core.semi_structured.queries import external_queries
from benchbox.sql_compat.semi_structured import translate_variant_query

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("engine", ["datafusion", "spark"])
@pytest.mark.parametrize(("query_ids", "message"), [(["SS01", "SS21"], "SS21"), (["SS01", "SS01"], "Duplicate")])
def test_external_reader_rejects_invalid_queries_before_opening_files(
    engine: str, query_ids: list[str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        read_external(engine, [Path("missing.parquet")], query_ids, 1, expected_rows=1)


def test_missing_or_unqualified_datafusion_binding_is_not_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> None:
        raise ModuleNotFoundError(name=name)

    monkeypatch.setattr(engines, "import_module", missing)
    with pytest.raises(RuntimeError, match="Install"):
        engine_version("datafusion")
    monkeypatch.setattr(engines, "import_module", lambda name: object())
    with pytest.raises(RuntimeError, match="Rebuild"):
        engine_version("datafusion")


@pytest.mark.parametrize("engine", ["datafusion", "spark"])
def test_every_canonical_query_translates_strictly(engine: str) -> None:
    queries = external_queries()
    assert list(queries) == [f"SS{index:02d}" for index in range(1, 21)]
    for sql in (translate_variant_query(engine, text, 1) for text in queries.values()):
        assert sql.startswith("WITH ") and "event_file_0" in sql and "VARIANT_GET" in sql.upper()
        assert "variant_extract" not in sql.lower()


@pytest.mark.parametrize("engine", ["datafusion", "spark"])
def test_translation_unions_each_file_and_keeps_variant_functions(engine: str) -> None:
    quote = "`" if engine == "spark" else ""
    sql = translate_variant_query(engine, external_queries()["SS13"], 2)
    union = f"SELECT {quote}event_id{quote}, {quote}data{quote} FROM {quote}event_file_%d{quote}"
    assert f"{union % 0} UNION ALL {union % 1}" in sql
    assert "CROSS JOIN LATERAL VARIANT_EXPLODE(VARIANT_GET(" in sql
    coupon = translate_variant_query(engine, external_queries()["SS16"], 1)
    assert "IS_VARIANT_NULL(" in coupon and "TRY_VARIANT_GET(" in coupon


def test_datafusion_refuses_multiple_files_before_opening_them(tmp_path: Path) -> None:
    files = [tmp_path / "a.parquet", tmp_path / "b.parquet"]
    for path in files:
        path.touch()
    gaps = query_gaps("datafusion", 2)
    assert set(gaps) == set(external_queries()) and query_gaps("datafusion", 1) == {} == query_gaps("spark", 2)
    with pytest.raises(ValueError, match=r"datafusion cannot run SS01, SS02.*UNION ALL"):
        read_external("datafusion", files, ["SS01", "SS02"], 1, expected_rows=1)
    with pytest.raises(ValueError, match="Unsupported external engine"):
        query_gaps("duckdb", 1)
