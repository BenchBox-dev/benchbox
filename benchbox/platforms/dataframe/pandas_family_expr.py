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

from benchbox.core.dataframe.window_spec import OrderKey

Evaluate = Callable[[pd.DataFrame], pd.Series]
SECONDS_PER_DAY = 86_400
UNIT_PER_SECOND = {"s": 1, "ms": 1_000, "us": 1_000_000, "ns": 1_000_000_000}


def arrow_series(values: pa.Array | pa.ChunkedArray, index: pd.Index) -> pd.Series:
    chunked = values if isinstance(values, pa.ChunkedArray) else pa.chunked_array([values])
    return pd.Series(pd.arrays.ArrowExtensionArray(chunked), index=index)


def to_arrow(series: pd.Series) -> pa.Array:
    if isinstance(series.dtype, pd.ArrowDtype):
        chunked = pa.chunked_array(series.array._pa_array)
    else:
        chunked = pa.chunked_array([pa.Array.from_pandas(series)])
    return chunked.combine_chunks() if chunked.num_chunks != 1 else chunked.chunk(0)


def as_arrow(series: pd.Series) -> pd.Series:
    if isinstance(series.dtype, pd.ArrowDtype):
        return series
    return arrow_series(to_arrow(series), series.index)


def literal_series(value: Any, frame: pd.DataFrame, arrow_type: pa.DataType | None = None) -> pd.Series:
    scalar = pa.scalar(value, type=arrow_type)
    return arrow_series(pa.repeat(scalar, len(frame)), frame.index)


def cast_array(array: pa.Array | pa.ChunkedArray, arrow_type: pa.DataType) -> pa.Array | pa.ChunkedArray:
    if pa.types.is_integer(array.type) and pa.types.is_decimal(arrow_type):
        array = array.cast(pa.decimal128(max(arrow_type.precision, 19 + arrow_type.scale), arrow_type.scale))
    return array.cast(arrow_type)


def cast_series(series: pd.Series, arrow_type: pa.DataType) -> pd.Series:
    if isinstance(series.dtype, pd.ArrowDtype):
        array = to_arrow(series)
        converted = cast_array(array, arrow_type)
        if pa.types.is_time(array.type) and (pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type)):
            converted = pc.replace_substring_regex(converted, r"\.0+$", "")
        return arrow_series(converted, series.index)
    return series.astype(pd.ArrowDtype(arrow_type))


def common_type(left: pa.DataType, right: pa.DataType) -> pa.DataType:
    if left == right or pa.types.is_null(right):
        return left
    if pa.types.is_null(left):
        return right
    if pa.types.is_integer(left) and pa.types.is_integer(right):
        return left if left.bit_width >= right.bit_width else right
    if pa.types.is_decimal(left) and pa.types.is_integer(right):
        return left
    if pa.types.is_integer(left) and pa.types.is_decimal(right):
        return right
    if pa.types.is_decimal(left) and pa.types.is_decimal(right):
        scale = max(left.scale, right.scale)
        return pa.decimal128(max(left.precision - left.scale, right.precision - right.scale) + scale, scale)
    if pa.types.is_floating(left) or pa.types.is_floating(right):
        if all(pa.types.is_floating(t) or pa.types.is_integer(t) for t in (left, right)):
            return pa.float64()
    if pa.types.is_string(left) or pa.types.is_large_string(left):
        if pa.types.is_string(right) or pa.types.is_large_string(right):
            return pa.large_string()
    raise TypeError(f"no common type for {left} and {right}")


def _positions(frame: pd.DataFrame, keys: Sequence[OrderKey]) -> np.ndarray:
    order = np.arange(len(frame))
    for key in reversed(keys):
        column = to_arrow(frame[key.column]).take(pa.array(order))
        ranked = pc.array_sort_indices(
            column,
            order="descending" if key.descending else "ascending",
            null_placement="at_end" if key.nulls_last else "at_start",
        )
        order = order[ranked.to_numpy(zero_copy_only=False)]
    return order


def _group_ids(frame: pd.DataFrame, partition_by: Sequence[str]) -> np.ndarray:
    if not partition_by:
        return np.zeros(len(frame), dtype=np.int64)
    return frame.groupby(list(partition_by), sort=False, dropna=False).ngroup().to_numpy()


def _ordered(frame: pd.DataFrame, order_by: Sequence[OrderKey], partition_by: Sequence[str], column: str | None):
    order = _positions(frame, order_by)
    ids = _group_ids(frame, partition_by)[order]
    values = None if column is None else frame[column].iloc[order].reset_index(drop=True)
    return order, ids, values


def _restore(frame: pd.DataFrame, order: np.ndarray, ordered: pd.Series) -> pd.Series:
    inverse = np.empty_like(order)
    inverse[order] = np.arange(len(order))
    restored = ordered.iloc[inverse]
    restored.index = frame.index
    return restored


def row_number(frame: pd.DataFrame, order_by: Sequence[OrderKey], partition_by: Sequence[str]) -> pd.Series:
    order, ids, _ = _ordered(frame, order_by, partition_by, None)
    ranks = pd.Series(ids).groupby(ids).cumcount() + 1
    return _restore(frame, order, arrow_series(pa.array(ranks.to_numpy(), pa.int64()), ranks.index))


def lead(frame: pd.DataFrame, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str]) -> pd.Series:
    order, ids, values = _ordered(frame, order_by, partition_by, column)
    return _restore(frame, order, values.groupby(ids).shift(-1))


def last_non_null(
    frame: pd.DataFrame, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str]
) -> pd.Series:
    order, ids, values = _ordered(frame, order_by, partition_by, column)
    return _restore(frame, order, values.groupby(ids).ffill())


def _extreme_codes(codes: np.ndarray, low: np.ndarray, high: np.ndarray, kind: str) -> np.ndarray:
    combine = np.maximum if kind == "max" else np.minimum
    levels = [codes]
    while (1 << len(levels)) <= len(codes):
        previous, half = levels[-1], 1 << (len(levels) - 1)
        levels.append(combine(previous[:-half], previous[half:]))
    span = high - low
    depth = np.floor(np.log2(span)).astype(np.int64)
    result = np.empty(len(codes), dtype=codes.dtype)
    for level in np.unique(depth):
        rows = depth == level
        table = levels[level]
        result[rows] = combine(table[low[rows]], table[high[rows] - (1 << level)])
    return result


def window_extreme(values: pd.Series, low: np.ndarray, high: np.ndarray, kind: str) -> pd.Series:
    codes, uniques = pd.factorize(values, sort=True, use_na_sentinel=True)
    missing = len(uniques) if kind == "min" else -1
    codes = np.where(codes < 0, missing, codes).astype(np.int32)
    picked = _extreme_codes(codes, low, high, kind)
    picked = np.where(picked == len(uniques), -1, picked)
    found = picked >= 0
    chosen = pd.Series(uniques.take(np.where(found, picked, 0)), index=values.index)
    return chosen.where(pd.Series(found, index=values.index))


def calendar_window(
    frame: pd.DataFrame,
    partition_by: Sequence[str],
    order_by: str,
    months: int,
    aggregates: dict[str, tuple[str, str]],
) -> pd.DataFrame:
    keys = [OrderKey(name) for name in (*partition_by, order_by)]
    ordered = frame.iloc[_positions(frame, keys)].reset_index(drop=True)
    if ordered.empty:
        return ordered.assign(**{name: ordered[column] for name, (_, column) in aggregates.items()})
    dates = pd.DatetimeIndex(to_arrow(ordered[order_by]).to_numpy(zero_copy_only=False).astype("datetime64[ns]"))
    if dates.isna().any():
        raise ValueError(f"calendar window order column {order_by} contains nulls")
    days = (dates - pd.Timestamp(0)).days.to_numpy().astype(np.int64)
    floor_days = ((dates - pd.DateOffset(months=months)) - pd.Timestamp(0)).days.to_numpy().astype(np.int64)
    ids = _group_ids(ordered, partition_by).astype(np.int64)
    stride = np.int64(1) << 40
    key = ids * stride + days
    high = np.searchsorted(key, key, side="right")
    low = np.searchsorted(key, ids * stride + floor_days, side="right")
    return ordered.assign(
        **{
            name: window_extreme(ordered[column], low, high, kind).astype(ordered[column].dtype)
            for name, (kind, column) in aggregates.items()
        }
    )


@dataclass(frozen=True)
class PandasExpr:
    evaluate: Evaluate
    name: str | None = None
    partition_by: tuple[str, ...] | None = None
    counts_rows: bool = False

    def alias(self, name: str) -> PandasExpr:
        return replace(self, name=name)

    def _derive(self, evaluate: Evaluate, *others: Any) -> PandasExpr:
        related = [o for o in (self, *others) if isinstance(o, PandasExpr)]
        partitions = [o.partition_by for o in related if o.partition_by is not None]
        if len(set(partitions)) > 1:
            raise NotImplementedError("one expression cannot combine windows with different partition keys")
        return PandasExpr(
            evaluate, self.name, partitions[0] if partitions else None, any(o.counts_rows for o in related)
        )

    def _binary(self, op: Callable[[Any, Any], Any], other: Any, reflected: bool = False) -> PandasExpr:
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            right = other.evaluate(frame) if isinstance(other, PandasExpr) else other
            left = self.evaluate(frame)
            return as_arrow(op(right, left) if reflected else op(left, right))

        return self._derive(evaluate, other)

    def __add__(self, other: Any) -> PandasExpr:
        return self._binary(operator.add, other)

    def __radd__(self, other: Any) -> PandasExpr:
        return self._binary(operator.add, other, True)

    def __sub__(self, other: Any) -> PandasExpr:
        return self._binary(operator.sub, other)

    def __rsub__(self, other: Any) -> PandasExpr:
        return self._binary(operator.sub, other, True)

    def __mul__(self, other: Any) -> PandasExpr:
        return self._binary(operator.mul, other)

    def __rmul__(self, other: Any) -> PandasExpr:
        return self._binary(operator.mul, other, True)

    def __eq__(self, other: Any) -> PandasExpr:
        return self._binary(operator.eq, other)

    def __ne__(self, other: Any) -> PandasExpr:
        return self._binary(operator.ne, other)

    def __lt__(self, other: Any) -> PandasExpr:
        return self._binary(operator.lt, other)

    def __le__(self, other: Any) -> PandasExpr:
        return self._binary(operator.le, other)

    def __gt__(self, other: Any) -> PandasExpr:
        return self._binary(operator.gt, other)

    def __ge__(self, other: Any) -> PandasExpr:
        return self._binary(operator.ge, other)

    def __and__(self, other: Any) -> PandasExpr:
        return self._binary(operator.and_, other)

    def __or__(self, other: Any) -> PandasExpr:
        return self._binary(operator.or_, other)

    def __invert__(self) -> PandasExpr:
        return self._derive(lambda frame: as_arrow(~self.evaluate(frame)))

    def __hash__(self) -> int:
        return id(self)

    def _map(self, apply: Callable[[pd.Series], pd.Series]) -> PandasExpr:
        return self._derive(lambda frame: as_arrow(apply(self.evaluate(frame))))

    def cast(self, arrow_type: pa.DataType) -> PandasExpr:
        return self._map(lambda series: cast_series(series, arrow_type))

    def cast_date(self) -> PandasExpr:
        return self.cast(pa.date32())

    def cast_int64(self) -> PandasExpr:
        return self.cast(pa.int64())

    def cast_string(self) -> PandasExpr:
        return self.cast(pa.large_string())

    def is_null(self) -> PandasExpr:
        return self._map(lambda series: series.isna())

    def is_not_null(self) -> PandasExpr:
        return self._map(lambda series: series.notna())

    def is_in(self, values: Sequence[Any]) -> PandasExpr:
        return self._map(lambda series: as_arrow(series.isin(list(values))).where(series.notna()))

    def abs(self) -> PandasExpr:
        return self._map(lambda series: series.abs())

    def floordiv(self, other: Any) -> PandasExpr:
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            divisor = other.evaluate(frame) if isinstance(other, PandasExpr) else other
            numerator = self.evaluate(frame)
            if isinstance(divisor, pd.Series):
                return as_arrow(numerator // divisor.where(divisor != 0))
            return as_arrow(
                numerator // divisor if divisor != 0 else numerator.where(pd.Series(False, index=numerator.index))
            )

        return self._derive(evaluate, other)

    def concat_str(self, *others: Any) -> PandasExpr:
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            parts = [self.evaluate(frame)] + [
                other.evaluate(frame) if isinstance(other, PandasExpr) else literal_series(other, frame)
                for other in others
            ]
            arrays = [to_arrow(part).cast(pa.large_string()) for part in parts]
            joined = pc.binary_join_element_wise(*arrays, pa.scalar("", pa.large_string()), null_handling="emit_null")
            return arrow_series(joined, frame.index)

        return self._derive(evaluate, *others)

    @property
    def dt(self) -> PandasDatetime:
        return PandasDatetime(self)

    @property
    def str(self) -> PandasString:
        return PandasString(self)

    def eq_null_safe(self, other: Any) -> PandasExpr:
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            right = other.evaluate(frame) if isinstance(other, PandasExpr) else literal_series(other, frame)
            left = self.evaluate(frame)
            both_null = left.isna() & right.isna()
            return as_arrow(((left == right).fillna(False) | both_null).astype("bool"))

        return self._derive(evaluate, other)

    def cum_sum(self) -> PandasCumulative:
        return PandasCumulative(self)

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
    finish: tuple[Callable[[pd.Series], pd.Series], ...] = ()

    def alias(self, name: str) -> PandasAggregate:
        return replace(self, name=name)

    def _then(self, apply: Callable[[pd.Series], pd.Series]) -> PandasAggregate:
        return replace(self, finish=(*self.finish, apply))

    def cast(self, arrow_type: pa.DataType) -> PandasAggregate:
        return self._then(lambda series: cast_series(as_arrow(series), arrow_type))

    def cast_date(self) -> PandasAggregate:
        return self.cast(pa.date32())

    def cast_int64(self) -> PandasAggregate:
        return self.cast(pa.int64())


@dataclass(frozen=True)
class PandasDatetime:
    source: PandasExpr

    def year(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.year)

    def month(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.month)

    def day(self) -> PandasExpr:
        return self.source._map(lambda series: series.dt.day)

    def offset_days(self, days: int | PandasExpr) -> PandasExpr:
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            base = to_arrow(self.source.evaluate(frame)).cast(pa.int32())
            step = to_arrow(days.evaluate(frame)).cast(pa.int32()) if isinstance(days, PandasExpr) else days
            shifted = pc.add(base, step)
            values = pc.fill_null(shifted, 0).to_numpy(zero_copy_only=False).astype(np.int32)
            mask = pc.is_null(shifted).to_numpy(zero_copy_only=False)
            return arrow_series(pa.array(values, pa.date32(), mask=mask), frame.index)

        return self.source._derive(evaluate, days)

    def offset_years(self, years: int) -> PandasExpr:
        def shift(series: pd.Series) -> pd.Series:
            stamps = pd.DatetimeIndex(to_arrow(series).to_numpy(zero_copy_only=False)) + pd.DateOffset(years=years)
            return arrow_series(pa.array(stamps.values, from_pandas=True).cast(pa.date32()), series.index)

        return self.source._map(shift)

    def total_days(self) -> PandasExpr:
        def whole_days(series: pd.Series) -> pd.Series:
            per_day = SECONDS_PER_DAY * UNIT_PER_SECOND[series.dtype.pyarrow_dtype.unit]
            ticks = series.astype(pd.ArrowDtype(pa.int64()))
            return (ticks.abs() // per_day).where(ticks >= 0, -(ticks.abs() // per_day))

        return self.source._map(whole_days)


def _prefix_length(values: pa.Array, pattern: str) -> pa.Array:
    matched = pc.extract_regex(values, f"(?s)^(?P<prefix>.*?)(?:{pattern})")
    return pc.utf8_length(pc.struct_field(matched, "prefix"))


@dataclass(frozen=True)
class PandasString:
    source: PandasExpr

    def _array(self, apply: Callable[[pa.Array], pa.Array]) -> PandasExpr:
        return self.source._derive(
            lambda frame: arrow_series(apply(to_arrow(self.source.evaluate(frame))), frame.index)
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

    def to_lowercase(self) -> PandasExpr:
        return self.source._map(lambda series: series.str.lower())

    def starts_with(self, prefix: str) -> PandasExpr:
        return self.source._map(lambda series: series.str.startswith(prefix))

    def to_time(self, arrow_type: pa.DataType) -> PandasExpr:
        return self._array(lambda values: pc.strptime(values, format="%H:%M:%S", unit="s").cast(arrow_type))

    def len_chars(self) -> PandasExpr:
        return self._array(pc.utf8_length)

    def position(self, substr: str) -> PandasExpr:
        needle = re.escape(substr)
        return self._array(
            lambda values: pc.if_else(
                pc.is_null(values),
                pa.scalar(None, pa.int32()),
                pc.add(pc.coalesce(_prefix_length(values, needle), pa.scalar(-1, pa.int32())), 1),
            )
        )

    def regex_find(self, pattern: str) -> PandasExpr:
        return self._array(lambda values: _prefix_length(values, pattern))

    def replace(self, pattern: str, value: str) -> PandasExpr:
        return self._array(lambda values: pc.replace_substring_regex(values, pattern, value, max_replacements=1))


@dataclass(frozen=True)
class PandasCumulative:
    source: PandasExpr

    def over(self, partition_by: str | Sequence[str], order_by: str | Sequence[str]) -> PandasExpr:
        partition = [partition_by] if isinstance(partition_by, str) else list(partition_by)
        order = [OrderKey(order_by)] if isinstance(order_by, str) else [OrderKey(name) for name in order_by]

        def evaluate(frame: pd.DataFrame) -> pd.Series:
            ordered, ids, _ = _ordered(frame, order, partition, None)
            values = self.source.evaluate(frame).iloc[ordered].reset_index(drop=True)
            return _restore(frame, ordered, cumulative_sum(values, ids))

        return PandasExpr(evaluate, self.source.name, tuple(partition))


def column(name: str) -> PandasExpr:
    return PandasExpr(lambda frame: as_arrow(frame[name]), name)


def literal(value: Any) -> PandasExpr:
    if isinstance(value, PandasExpr):
        return value
    return PandasExpr(lambda frame: literal_series(value, frame), "literal")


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
        def evaluate(frame: pd.DataFrame) -> pd.Series:
            left, right = _unify(_branch(self.value, frame), _branch(other, frame))
            condition = to_arrow(self.condition.evaluate(frame))
            return arrow_series(pc.if_else(pc.fill_null(condition, False), left, right), frame.index)

        return self.condition._derive(evaluate, self.value, other)


def _branch(value: Any, frame: pd.DataFrame) -> pa.Array | Any:
    if isinstance(value, PandasExpr):
        return to_arrow(value.evaluate(frame))
    return value


def _unify(left: Any, right: Any) -> tuple[pa.Array | pa.Scalar, pa.Array | pa.Scalar]:
    if not isinstance(left, pa.Array) and isinstance(right, pa.Array):
        return pa.scalar(left, type=right.type), right
    if isinstance(left, pa.Array) and not isinstance(right, pa.Array):
        return left, pa.scalar(right, type=left.type)
    target = common_type(left.type, right.type)
    return cast_array(left, target), cast_array(right, target)


def when(condition: PandasExpr) -> PandasWhen:
    return PandasWhen(condition)


def coalesce(*values: Any) -> PandasExpr:
    exprs = [literal(value) for value in values]

    def evaluate(frame: pd.DataFrame) -> pd.Series:
        arrays = [to_arrow(expr.evaluate(frame)) for expr in exprs]
        target = arrays[0].type
        for array in arrays[1:]:
            target = common_type(target, array.type)
        return arrow_series(pc.coalesce(*(cast_array(array, target) for array in arrays)), frame.index)

    return exprs[0]._derive(evaluate, *exprs[1:])


def windowed(partition_by: Sequence[str], evaluate: Evaluate) -> PandasExpr:
    return PandasExpr(evaluate, None, tuple(partition_by))


def extreme(kind: str, *values: Any) -> PandasExpr:
    exprs = [literal(value) for value in values]
    reduce = pc.min_element_wise if kind == "least" else pc.max_element_wise

    def evaluate(frame: pd.DataFrame) -> pd.Series:
        arrays = [to_arrow(expr.evaluate(frame)) for expr in exprs]
        target = arrays[0].type
        for array in arrays[1:]:
            target = common_type(target, array.type)
        return arrow_series(reduce(*(cast_array(array, target) for array in arrays), skip_nulls=True), frame.index)

    return exprs[0]._derive(evaluate, *exprs[1:])


def cumulative_sum(values: pd.Series, ids: np.ndarray) -> pd.Series:
    array = to_arrow(values)
    if not pa.types.is_decimal(array.type):
        return values.groupby(ids).cumsum().where(values.notna())
    scale = array.type.scale
    exact = pc.multiply(array, pa.scalar(Decimal(10) ** scale)).cast(pa.decimal128(38, 0)).cast(pa.int64())
    ints = pd.Series(pc.fill_null(exact, 0).to_numpy(zero_copy_only=False), index=values.index)
    running = pa.array(ints.groupby(ids).cumsum().to_numpy(), pa.int64(), mask=array.is_null().to_numpy(False))
    restored = pc.multiply(running.cast(pa.decimal128(20, 0)), pa.scalar(Decimal(1).scaleb(-scale)))
    return arrow_series(restored.cast(array.type), values.index)


def row_count() -> PandasExpr:
    return PandasExpr(lambda frame: literal_series(frame.attrs.get("rows", len(frame)), frame), "len", None, True)
