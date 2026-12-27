from __future__ import annotations

from decimal import Decimal
from typing import Any

import pandas as pd
import pyarrow as pa
from dask.dataframe.dispatch import from_pyarrow_table_dispatch
from dask.dataframe.extensions import make_scalar
from distributed.diagnostics.plugin import WorkerPlugin

_dask_from_arrow = from_pyarrow_table_dispatch.dispatch(pd.DataFrame)


def _from_arrow_keeping_decimals(meta: pd.DataFrame, table: pa.Table, **kwargs: Any) -> pd.DataFrame:
    decimals = {
        dtype.pyarrow_dtype: dtype
        for dtype in meta.dtypes
        if isinstance(dtype, pd.ArrowDtype) and pa.types.is_decimal(dtype.pyarrow_dtype)
    }
    if decimals:
        strings = pd.StringDtype("pyarrow")
        if strings in meta.dtypes.values:
            decimals.update({pa.string(): strings, pa.large_string(): strings})
        kwargs.setdefault("types_mapper", decimals.get)
    return _dask_from_arrow(meta, table, **kwargs)


make_scalar.register(Decimal, lambda _: Decimal(1))
from_pyarrow_table_dispatch.register(pd.DataFrame, _from_arrow_keeping_decimals)


class DecimalSupport(WorkerPlugin):
    name = "benchbox-decimals"
