from __future__ import annotations

import pytest

from benchbox.core.dataframe.compat import _to_list

pytestmark = [pytest.mark.unit, pytest.mark.medium]

pa = pytest.importorskip("pyarrow")
pd = pytest.importorskip("pandas")
dd = pytest.importorskip("dask.dataframe")


class _ColumnWithoutToList:
    def __init__(self, values):
        self._values = values

    def tolist(self):
        raise TypeError("cuDF does not support conversion to host memory via the `tolist()` method.")

    def to_arrow(self):
        return pa.array(self._values)


@pytest.mark.parametrize(
    "values",
    [
        _ColumnWithoutToList([3, 1, 2]),
        pd.Series([3, 1, 2]),
        pd.Series([3, 1, 2]).unique(),
        dd.from_pandas(pd.Series([3, 1, 2]), npartitions=2),
        (3, 1, 2),
    ],
    ids=["no_tolist", "pandas", "numpy", "dask", "tuple"],
)
def test_to_list_returns_python_values(values):
    assert _to_list(values) == [3, 1, 2]
