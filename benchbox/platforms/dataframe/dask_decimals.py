from __future__ import annotations

from decimal import Decimal
from threading import Lock
from typing import Any
from uuid import uuid4

import pandas as pd
import pyarrow as pa
from dask.dataframe.dispatch import from_pyarrow_table_dispatch
from dask.dataframe.extensions import make_scalar
from distributed.diagnostics.plugin import WorkerPlugin

_dispatch_lock = Lock()
_users = 0
_dask_from_arrow: Any = None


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


def _decimal_example(_: Decimal) -> Decimal:
    return Decimal(1)


class DecimalSupport(WorkerPlugin):
    def __init__(self) -> None:
        self.name = f"benchbox-decimals-{uuid4().hex}"

    def setup(self, worker: Any) -> None:
        global _users, _dask_from_arrow
        with _dispatch_lock:
            if not _users:
                _dask_from_arrow = from_pyarrow_table_dispatch.dispatch(pd.DataFrame)
                from_pyarrow_table_dispatch.register(pd.DataFrame, _from_arrow_keeping_decimals)
                if Decimal not in make_scalar._lookup:
                    make_scalar.register(Decimal, _decimal_example)
            _users += 1

    def teardown(self, worker: Any) -> None:
        global _users
        with _dispatch_lock:
            if _users <= 0:
                return
            _users -= 1
            if not _users:
                if from_pyarrow_table_dispatch.dispatch(pd.DataFrame) is _from_arrow_keeping_decimals:
                    from_pyarrow_table_dispatch.register(pd.DataFrame, _dask_from_arrow)
                if make_scalar._lookup.get(Decimal) is _decimal_example:
                    del make_scalar._lookup[Decimal]
