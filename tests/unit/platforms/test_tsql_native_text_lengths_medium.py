from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from benchbox.core.benchmark_registry import list_benchmark_ids
from tests.unit.platforms._tsql_native_ddl import UNSIZED_TEXT, create_schema, native_ddl, on_both_platforms

pytestmark = [pytest.mark.unit, pytest.mark.medium]

BENCHMARKS_WITHOUT_TSQL_DDL = {"datavault", "semi_structured", "vector_search"}


@pytest.mark.parametrize("benchmark_id", sorted(set(list_benchmark_ids()) - BENCHMARKS_WITHOUT_TSQL_DDL))
@on_both_platforms
def test_no_native_table_has_an_unsized_text_column(adapter_class, benchmark_id, monkeypatch) -> None:
    statements = native_ddl(adapter_class, benchmark_id, monkeypatch)

    assert statements
    assert not [statement for statement in statements if UNSIZED_TEXT.search(statement)]


@pytest.mark.parametrize("benchmark_id", sorted(BENCHMARKS_WITHOUT_TSQL_DDL))
@on_both_platforms
def test_benchmarks_left_out_above_create_no_table_at_all(adapter_class, benchmark_id, monkeypatch) -> None:
    connection = MagicMock()

    with pytest.raises(Exception):
        create_schema(adapter_class, benchmark_id, monkeypatch, connection)

    assert not [call for call in connection.cursor.return_value.execute.call_args_list if "CREATE TABLE" in str(call)]
