from __future__ import annotations

import pytest

from benchbox.core.tpcdi.dataframe.mapping import mapping_problems

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def test_every_etl_sql_file_is_mirrored_by_a_current_polars_function():
    assert mapping_problems() == []
