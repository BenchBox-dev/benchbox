from __future__ import annotations

from collections.abc import Iterator

import pytest

from benchbox.core.flightdata.dataframe_queries import set_parameter_overrides as override_flightdata
from benchbox.core.nyctaxi.dataframe_queries.parameters import set_parameter_overrides as override_nyctaxi
from benchbox.core.tsbs_devops.dataframe_queries.parameters import set_parameter_overrides as override_tsbs_devops


@pytest.fixture(autouse=True)
def reset_query_parameters() -> Iterator[None]:
    yield
    for override in (override_flightdata, override_nyctaxi, override_tsbs_devops):
        override(None)
