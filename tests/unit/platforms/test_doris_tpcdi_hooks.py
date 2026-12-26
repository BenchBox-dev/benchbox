from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME
from benchbox.platforms.doris_tpcdi import DorisTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def test_stream_load_reads_empty_fields_as_null_without_column_expressions():
    spec = parse_ingest_spec(STEPS_BY_NAME["daily_market"].path.read_text(encoding="utf-8"))

    headers = DorisTPCDIHooks(None).stream_headers(spec, "/data/o'brien.txt")

    assert headers["empty_field_as_null"] == "true"
    assert headers["strict_mode"] == "true"
    assert headers["columns"] == "dm_date,dm_s_symb,dm_close,dm_high,dm_low,dm_vol,filename='/data/o\\'brien.txt'"


def test_a_table_is_overwritten_with_the_table_keyword_and_named_columns(monkeypatch):
    hooks = DorisTPCDIHooks(None)
    monkeypatch.setattr(hooks, "execute", lambda *_: SimpleNamespace(fetchall=lambda: [("TradeID",), ("Status",)]))

    assert hooks.overwrite_statement(None, "DimTrade", "DimTrade__shadow") == (
        "INSERT OVERWRITE TABLE DimTrade (`TradeID`, `Status`) SELECT `TradeID`, `Status` FROM DimTrade__shadow"
    )
