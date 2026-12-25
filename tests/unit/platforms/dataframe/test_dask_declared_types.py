from __future__ import annotations

import os
from decimal import Decimal

import pandas as pd
import pyarrow as pa
import pytest

pytest.importorskip("dask")

from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter, _restore_partition_types

pytestmark = pytest.mark.unit

DECLARED = {"amount": pd.ArrowDtype(pa.decimal128(38, 2)), "name": pd.ArrowDtype(pa.string())}


def lost_types(amounts: list, names: list) -> pd.DataFrame:
    return pd.DataFrame({"amount": pd.Series(amounts, dtype=object), "name": pd.Series(names, dtype=object)})


@pytest.mark.medium
def test_closing_the_adapter_leaves_the_environment_as_it_found_it():
    before = dict(os.environ)

    DaskDataFrameAdapter().close()

    assert dict(os.environ) == before


@pytest.mark.fast
def test_values_dask_returned_as_objects_come_back_exactly_in_their_declared_types():
    amounts = [Decimal("9" * 36 + ".99"), Decimal("-" + "9" * 36 + ".99"), Decimal("0.01"), None, pd.NA]
    names = ["a", "", None, pd.NA, "e"]

    restored = _restore_partition_types(lost_types(amounts, names), DECLARED)

    assert dict(restored.dtypes) == DECLARED
    assert pa.array(restored["amount"]).to_pylist() == [*amounts[:3], None, None]
    assert pa.array(restored["name"]).to_pylist() == ["a", "", None, None, "e"]


@pytest.mark.fast
def test_an_empty_partition_still_gets_the_declared_types():
    restored = _restore_partition_types(lost_types([], []), DECLARED)

    assert len(restored) == 0
    assert dict(restored.dtypes) == DECLARED


@pytest.mark.fast
@pytest.mark.parametrize("amount", [Decimal("1.005"), Decimal("1" + "0" * 36 + ".00"), 1.5])
def test_a_value_the_declared_type_cannot_hold_exactly_fails(amount):
    with pytest.raises((pa.ArrowInvalid, pa.ArrowTypeError, TypeError)):
        _restore_partition_types(lost_types([amount], ["a"]), DECLARED)
