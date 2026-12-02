from __future__ import annotations

import pytest

from benchbox.core.query_catalog import get_sql_render, list_query_ids, query_source_path

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_query_catalog_resolves_templates_beside_notices() -> None:
    assert len(list_query_ids("tpch")) == 22
    assert query_source_path("tpch", "1") == "benchbox/_binaries/tpc-h/templates/queries/1.sql"
    assert "select" in get_sql_render("tpch", "1").sql.lower()

    assert len(list_query_ids("tpcds")) == 99
    assert query_source_path("tpcds", "1") == "_sources/tpc-ds/query_templates/query1.tpl"
    assert "select" in get_sql_render("tpcds", "1").sql.lower()
