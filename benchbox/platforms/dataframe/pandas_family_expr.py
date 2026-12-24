from __future__ import annotations

import operator
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
from pandas.api.indexers import BaseIndexer

from benchbox.core.dataframe.window_spec import OrderKey

Evaluate = Callable[[pd.DataFrame], pd.Series]
Apply = Callable[[pd.Series], pd.Series]


def arrow_series(values: pa.Array | pa.ChunkedArray, index: pd.Index) -> pd.Series:
    chunked = values if isinstance(values, pa.ChunkedArray) else pa.chunked_array([values])
    return pd.Series(pd.arrays.ArrowExtensionArray(chunked), index=index)


def to_arrow(series: pd.Series) -> pa.Array:
    return pa.chunked_array(series.array.__arrow_array__()).combine_chunks()


def as_arrow(series: pd.Series) -> pd.Series:
    if isinstance(series.dtype, pd.ArrowDtype):
        return series
    return arrow_series(pa.Array.from_pandas(series), series.index)


def cast_array(array: pa.Array, arrow_type: pa.DataType) -> pa.Array:
    if pa.types.is_integer(array.type) and pa.types.is_decimal(arrow_type):
        array = array.cast(pa.decimal128(max(arrow_type.precision, 19 + arrow_type.scale), arrow_type.scale))
    return array.cast(arrow_type)


def cast_series(series: pd.Series, arrow_type: pa.DataType) -> pd.Series:
    array = to_arrow(series)
    converted = cast_array(array, arrow_type)
    if pa.types.is_time(array.type) and pa.types.is_large_string(arrow_type):
        converted = pc.replace_substring_regex(converted, r"\.0+$", "")
    return arrow_series(converted, series.index)


def _ordered(frame: pd.DataFrame, order_by: Sequence[OrderKey], partition_by: Sequence[str]) -> Any:
    if not all(key.nulls_last for key in order_by):
        raise NotImplementedError("ordered windows on the pandas family place nulls last")
    ordered = frame.sort_values(
        [key.column for key in order_by], ascending=[not key.descending for key in order_by], kind="stable"
    )
    keys = list(partition_by) or np.zeros(len(ordered), dtype=np.int64)
    return ordered.groupby(keys, sort=False, dropna=False)


def row_number(frame: pd.DataFrame, order_by: Sequence[OrderKey], partition_by: Sequence[str]) -> pd.Series:
    return as_arrow((_ordered(frame, order_by, partition_by).cumcount() + 1).sort_index())


def lead(frame: pd.DataFrame, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str]) -> pd.Series:
    return _ordered(frame, order_by, partition_by)[column].shift(-1).sort_index()


def last_non_null(
    frame: pd.DataFrame, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str]
) -> pd.Series:
    return _ordered(frame, order_by, partition_by)[column].ffill().sort_index()


class _Bounds(BaseIndexer):
    def get_window_bounds(self, num_values=0, min_periods=None, center=None, closed=None, step=None):
        return self.start, self.end


def calendar_window(
    frame: pd.DataFrame,
    partition_by: Sequence[str],
    order_by: str,
    months: int,
    aggregates: dict[str, tuple[str, str]],
) -> pd.DataFrame:
    ordered = frame.sort_values([*partition_by, order_by], kind="stable").reset_index(drop=True)
    if ordered[order_by].isna().any():
        raise ValueError(f"calendar window order column {order_by} contains nulls")
    dates = pd.DatetimeIndex(to_arrow(ordered[order_by]).to_numpy(zero_copy_only=False))
    partition = ordered.groupby(list(partition_by), sort=False, dropna=False).ngroup().to_numpy(np.int64) << 40
    days, floors = (
        index.values.astype("datetime64[D]").astype(np.int64) for index in (dates, dates - pd.DateOffset(months=months))
    )
    key = partition + days
    bounds = _Bounds(
        start=np.searchsorted(key, partition + floors, side="right"), end=np.searchsorted(key, key, side="right")
    )
    return ordered.assign(
        **{name: _window_extreme(ordered[column], bounds, kind) for name, (kind, column) in aggregates.items()}
    )


def _window_extreme(values: pd.Series, bounds: BaseIndexer, kind: str) -> pd.Series:
    codes, uniques = pd.factorize(values, sort=True)
    ranks = pd.Series(np.where(codes < 0, np.nan, codes))
    best = getattr(ranks.rolling(bounds, min_periods=1), kind)()
    picked = to_arrow(pd.Series(uniques, dtype=values.dtype)).take(pa.array(best, pa.int64(), from_pandas=True))
    return arrow_series(picked, values.index)


def _operator(op: Callable[[Any, Any], Any]) -> Callable[[PandasExpr, Any], PandasExpr]:
    def method(self: PandasExpr, other: Any) -> PandasExpr:
        other = literal(other)
        return self._derive(lambda frame: as_arrow(op(self.evaluate(frame), other.evaluate(frame))), other)

    return method


@dataclass(frozen=True, eq=False)
class PandasExpr:
    evaluate: Evaluate
    name: str | None = None
    partition_by: tuple[str, ...] | None = None

    __add__ = _operator(operator.add)
    __sub__ = _operator(operator.sub)
    __mul__ = _operator(operator.mul)
    __eq__ = _operator(operator.eq)
    __ne__ = _operator(operator.ne)
    __lt__ = _operator(operator.lt)
    __gt__ = _operator(operator.gt)
    __ge__ = _operator(operator.ge)
    __and__ = _operator(operator.and_)
    __or__ = _operator(operator.or_)

    def alias(self, name: str) -> PandasExpr:
        return replace(self, name=name)

    def _derive(self, evaluate: Evaluate, *others: PandasExpr) -> PandasExpr:
        partitions = {o.partition_by for o in (self, *others) if o.partition_by is not None}
        if len(partitions) > 1:
            raise NotImplementedError("one expression cannot combine windows with different partition keys")
        return PandasExpr(evaluate, self.name, partitions.pop() if partitions else None)

    def _map(self, apply: Apply) -> PandasExpr:
        return self._derive(lambda frame: as_arrow(apply(self.evaluate(frame))))

    def __invert__(self) -> PandasExpr:
        return self._map(operator.invert)

    def cast(self, arrow_type: pa.DataType) -> PandasExpr:
        return self._map(lambda series: cast_series(series, arrow_type))

    def cast_date(self) -> PandasExpr:
        return self.cast(pa.date32())

    def cast_int64(self) -> PandasExpr:
        return self.cast(pa.int64())

    def cast_string(self) -> PandasExpr:
        return self.cast(pa.large_string())

    def is_null(self) -> PandasExpr:
        return self._map(pd.Series.isna)

    def is_not_null(self) -> PandasExpr:
        return self._map(pd.Series.notna)

    def is_in(self, values: Sequence[Any]) -> PandasExpr:
        return self._map(lambda series: as_arrow(series.isin(list(values))).where(series.notna()))

    def abs(self) -> PandasExpr:
        return self._map(pd.Series.abs)

    def floordiv(self, other: Any) -> PandasExpr:
        other = literal(other)

        def evaluate(frame: pd.DataFrame) -> pd.Series:
            divisor = other.evaluate(frame)
            return as_arrow(self.evaluate(frame) // divisor.where(divisor != 0))

        return self._derive(evaluate, other)

    def eq_null_safe(self, other: Any) -> PandasExpr:
        other = literal(other)

        def evaluate(frame: pd.DataFrame) -> pd.Series:
            left, right = self.evaluate(frame), other.evaluate(frame)
            return (left == right).fillna(False) | (left.isna() & right.isna())

        return self._derive(evaluate, other)

    def concat_str(self, *others: Any) -> PandasExpr:
        parts = [self, *(literal(other) for other in others)]

        def evaluate(frame: pd.DataFrame) -> pd.Series:
            arrays = [to_arrow(part.evaluate(frame)).cast(pa.large_string()) for part in parts]
            separator = pa.scalar("", pa.large_string())
            return arrow_series(pc.binary_join_element_wise(*arrays, separator, null_handling="emit_null"), frame.index)

        return self._derive(evaluate, *parts[1:])

    def cum_sum(self) -> PandasCumulative:
        return PandasCumulative(self)

    @property
    def dt(self) -> PandasDatetime:
        return PandasDatetime(self)

    @property
    def str(self) -> PandasString:
        return PandasString(self)

    def sum(self) -> PandasAggregate:
        return PandasAggregate("sum", self, self.name)

    def min(self) -> PandasAggregate:
        return PandasAggregate("min", self, self.name)

    def max(self) -> PandasAggregate:
        return PandasAggregate("max", self, self.name)


@dataclass(frozen=True)
class PandasAggregate:
    kind: str
    source: PandasExpr
    name: str | None = None
    finish: tuple[Apply, ...] = ()

    def alias(self, name: str) -> PandasAggregate:
        return replace(self, name=name)

    def cast(self, arrow_type: pa.DataType) -> PandasAggregate:
        return replace(self, finish=(*self.finish, lambda series: cast_series(as_arrow(series), arrow_type)))

    def cast_date(self) -> PandasAggregate:
        return self.cast(pa.date32())

    def cast_string(self) -> PandasAggregate:
        return self.cast(pa.large_string())


@dataclass(frozen=True)
class PandasCumulative:
    source: PandasExpr

    def over(self, partition_by: str, order_by: str) -> PandasExpr:
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            values = self.source.evaluate(frame)
            if not pa.types.is_decimal(values.dtype.pyarrow_dtype):
                raise NotImplementedError("running sums on the pandas family take decimal columns")
            grouped = _ordered(frame.assign(__value=values), [OrderKey(order_by)], [partition_by])["__value"]
            running = grouped.transform(lambda group: group.astype(object).fillna(Decimal(0)).cumsum()).sort_index()
            exact = pa.array(running.where(values.notna(), None).tolist(), values.dtype.pyarrow_dtype)
            return arrow_series(exact, frame.index)

        return PandasExpr(evaluate, self.source.name, (partition_by,))


@dataclass(frozen=True)
class PandasString:
    source: PandasExpr

    def _array(self, kernel: Callable[[pa.Array], pa.Array]) -> PandasExpr:
        return self.source._derive(
            lambda frame: arrow_series(kernel(to_arrow(self.source.evaluate(frame))), frame.index)
        )

    def slice(self, offset: int, length: int | None = None) -> PandasExpr:
        stop = None if length is None else offset + length
        return self.source._map(lambda series: series.str.slice(offset, stop))

    def trim(self, chars: str = " ") -> PandasExpr:
        return self.source._map(lambda series: series.str.strip(chars))

    def rtrim(self, chars: str = " ") -> PandasExpr:
        return self.source._map(lambda series: series.str.rstrip(chars))

    def to_uppercase(self) -> PandasExpr:
        return self.source._map(lambda series: series.str.upper())

    def starts_with(self, prefix: str) -> PandasExpr:
        return self.source._map(lambda series: series.str.startswith(prefix))

    def len_chars(self) -> PandasExpr:
        return self._array(pc.utf8_length)

    def regex_find(self, pattern: str) -> PandasExpr:
        return self._array(lambda values: _prefix_length(values, pattern))

    def position(self, substr: str) -> PandasExpr:
        def one_based(values: pa.Array) -> pa.Array:
            found = pc.add(pc.fill_null(_prefix_length(values, re.escape(substr)), -1), 1)
            return pc.if_else(pc.is_null(values), pa.scalar(None, found.type), found)

        return self._array(one_based)

    def replace(self, pattern: str, value: str) -> PandasExpr:
        return self._array(lambda values: pc.replace_substring_regex(values, pattern, value, max_replacements=1))

    def to_time(self, arrow_type: pa.DataType) -> PandasExpr:
        return self._array(lambda values: pc.strptime(values, format="%H:%M:%S", unit="s").cast(arrow_type))


def _prefix_length(values: pa.Array, pattern: str) -> pa.Array:
    matched = pc.extract_regex(values, f"(?s)^(?P<prefix>.*?)(?:{pattern})")
    return pc.utf8_length(pc.struct_field(matched, "prefix"))


@dataclass(frozen=True)
class PandasDatetime:
    source: PandasExpr

    def year(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.year)

    def month(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.month)

    def day(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.day)

    def total_days(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.days)

    def offset_days(self, days: int | PandasExpr) -> PandasExpr:
        days = literal(days)

        def evaluate(frame: pd.DataFrame) -> pd.Series:
            seconds = pc.multiply(to_arrow(days.evaluate(frame)).cast(pa.int64()), 86_400)
            moved = pc.add(to_arrow(self.source.evaluate(frame)), seconds.cast(pa.duration("s")))
            return arrow_series(moved.cast(pa.date32()), frame.index)

        return self.source._derive(evaluate, days)

    def offset_years(self, years: int) -> PandasExpr:
        def shift(series: pd.Series) -> pd.Series:
            stamps = pd.DatetimeIndex(to_arrow(series).to_numpy(zero_copy_only=False)) + pd.DateOffset(years=years)
            return arrow_series(pa.array(stamps.values, from_pandas=True).cast(pa.date32()), series.index)

        return self.source._map(shift)


def column(name: str) -> PandasExpr:
    return PandasExpr(lambda frame: as_arrow(frame[name]), name)


def literal(value: Any) -> PandasExpr:
    if isinstance(value, PandasExpr):
        return value
    return PandasExpr(
        lambda frame: arrow_series(pa.repeat(pa.scalar(value), len(frame)), frame.index),
        "literal",
    )


def combine(kernel: Callable[..., pa.Array], values: Sequence[Any], condition: PandasExpr | None = None) -> PandasExpr:
    exprs = [literal(value) for value in values]

    def evaluate(frame: pd.DataFrame) -> pd.Series:
        arrays = [to_arrow(expr.evaluate(frame)) for expr in exprs]
        schemas = [pa.schema([("value", array.type)]) for array in arrays]
        target = pa.unify_schemas(schemas, promote_options="permissive").field("value").type
        arrays = [cast_array(array, target) for array in arrays]
        if condition is not None:
            arrays = [pc.fill_null(to_arrow(condition.evaluate(frame)), False), *arrays]
        return arrow_series(kernel(*arrays), frame.index)

    first = condition if condition is not None else exprs[0]
    return first._derive(evaluate, *exprs)


@dataclass(frozen=True)
class PandasWhen:
    condition: PandasExpr

    def then(self, value: Any) -> PandasThen:
        return PandasThen(self.condition, value)


@dataclass(frozen=True)
class PandasThen:
    condition: PandasExpr
    value: Any

    def otherwise(self, other: Any) -> PandasExpr:
        return combine(pc.if_else, (self.value, other), self.condition)
