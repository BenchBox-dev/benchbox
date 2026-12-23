from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from benchbox.platforms.trino_tpcdi import TrinoTPCDIHooks, bind_named_parameters

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_the_visibility_session_is_a_new_connection_not_the_writer_or_its_cursor():
    writer = MagicMock(name="writer")
    opened = MagicMock(name="opened")
    adapter = MagicMock()
    adapter._connect_with_params.return_value = opened
    hooks = TrinoTPCDIHooks(adapter)

    session = hooks.visibility_session(writer)

    assert session.connection is opened
    assert session.connection is not writer
    writer.cursor.assert_not_called()
    adapter.new_stream_connection.assert_not_called()
    session.close()
    opened.close.assert_called_once_with()
    writer.close.assert_not_called()


def test_publication_replaces_dimensions_before_the_rows_that_point_at_them_and_appends_messages():
    hooks = TrinoTPCDIHooks(MagicMock())
    connection = MagicMock()
    swaps = {name: f"{name}__shadow" for name in ("DImessages", "FactWatches", "DimAccount", "DimCustomer")}

    hooks.publish(connection, swaps)

    statements = [call.args[0] for call in connection.cursor.return_value.execute.call_args_list]
    assert [statement.split(" AS ")[0] for statement in statements[:4]] == [
        "CREATE OR REPLACE TABLE DimCustomer",
        "CREATE OR REPLACE TABLE DimAccount",
        "CREATE OR REPLACE TABLE FactWatches",
        "INSERT INTO DImessages SELECT * FROM DImessages__shadow",
    ]


def test_named_parameters_are_not_bound_inside_string_literals():
    assert bind_named_parameters("SELECT ':id', :id, 'a''b' WHERE x = :name", {"id": 1, "name": "o'k"}) == (
        "SELECT ':id', 1, 'a''b' WHERE x = 'o''k'"
    )
