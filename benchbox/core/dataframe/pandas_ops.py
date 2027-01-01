from __future__ import annotations

import operator
from collections.abc import Callable
from decimal import Decimal, localcontext
from functools import cache, partial
from itertools import repeat
from typing import Any

import numpy as np

_DIGITS_FOR_LARGE_SUMS = 12
_PRODUCT_SAFE_DIGITS = 17
_SQL_DECIMAL_DIGITS = 38
_WIDEST_DECIMAL_DIGITS = 76
_EXACT_FLOAT_POWER_OF_TEN = 22
_EXACT_FLOAT_INTEGERS = 2**53
_HALF_NOISE_UNITS = 1e-8
_HALF_NOISE_RELATIVE = 2.0**-51
_HALF_NOISE_CEILING = 0.005
_VELTKAMP_SPLITTER = float(2**27 + 1)
_HALF_REVENUE_UNIT = 0.00005
_EXACT_REDUCTIONS = ("sum", "min", "max")


def is_lazy_frame(value: Any) -> bool:
    return hasattr(value, "dask") and hasattr(value, "npartitions")


def _partition_where(condition: Any, if_true: Any, if_false: Any) -> Any:
    import pandas as pd

    mask = condition.to_numpy(dtype=bool, na_value=False)
    return pd.Series(np.where(mask, if_true, if_false), index=condition.index)


def where(condition: Any, if_true: Any, if_false: Any) -> Any:
    if is_decimal(if_true):
        return if_true.where(condition.fillna(False), if_false)
    if is_decimal(if_false):
        return if_false.where(~condition.fillna(False), if_true)
    if not is_lazy_frame(condition):
        return np.where(condition, if_true, if_false)
    import dask.dataframe as dd

    return dd.map_partitions(_partition_where, condition, if_true, if_false)


def select(conditions: list[Any], choices: list[Any], default: Any) -> Any:
    if not any(is_lazy_frame(condition) for condition in conditions):
        return np.select(conditions, choices, default=default)
    result = default
    for condition, choice in reversed(list(zip(conditions, choices, strict=True))):
        result = where(condition, choice, result)
    return result


def materialize(*values: Any) -> Any:
    lazy = [value for value in values if hasattr(value, "compute")]
    if not lazy:
        return values if len(values) > 1 else values[0]
    import dask

    computed = iter(dask.compute(*lazy))
    resolved = tuple(next(computed) if hasattr(value, "compute") else value for value in values)
    return resolved if len(resolved) > 1 else resolved[0]


def materialize_result(result: Any) -> Any:
    import dask
    import pandas as pd
    from dask.base import is_dask_collection

    if isinstance(result, pd.Series):
        if result.dtype != object:
            return result
        (values,) = dask.compute(result.tolist())
        return pd.Series(values, index=result.index, name=result.name)
    if not isinstance(result, pd.DataFrame):
        return dask.compute(result)[0]
    lazy = {
        position: result.iloc[:, position].tolist()
        for position, dtype in enumerate(result.dtypes)
        if dtype == object and any(map(is_dask_collection, result.iloc[:, position]))
    }
    if not lazy:
        return result
    result = result.copy(deep=False)
    for position, values in dask.compute(lazy)[0].items():
        result.isetitem(position, values)
    return result


def to_datetime(series: Any) -> Any:
    if is_lazy_frame(series):
        import dask.dataframe as dd

        return dd.to_datetime(series)
    import pandas as pd

    return pd.to_datetime(series)


def is_decimal(values: Any) -> bool:
    arrow_type = getattr(getattr(values, "dtype", None), "pyarrow_dtype", None)
    if arrow_type is None:
        return False
    import pyarrow as pa

    return pa.types.is_decimal(arrow_type)


def _arrow_floats(amounts: Any) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    kind = amounts.type
    decimal_of_width = {128: pa.decimal128, 256: pa.decimal256}.get(kind.bit_width)
    if decimal_of_width and 0 <= kind.scale <= _EXACT_FLOAT_POWER_OF_TEN:
        whole = decimal_of_width(kind.precision, 0)
        chunks = pa.chunked_array([chunk.view(whole) for chunk in amounts.chunks], whole)
        units = pc.cast(chunks, pa.float64(), safe=False)
        peak = pc.max(pc.abs(units)).as_py()
        if peak is None or peak < _EXACT_FLOAT_INTEGERS:
            return pc.divide(units, float(10**kind.scale))
    return pc.cast(pc.cast(amounts, pa.string()), pa.float64())


def to_float(value: Any) -> Any:
    if not is_decimal(value):
        return float(value) if isinstance(value, Decimal) else value
    if is_lazy_frame(value):
        return value.map_partitions(to_float, meta=(value.name, "float64[pyarrow]"))
    import pandas as pd

    floats = _arrow_floats(value.array.__arrow_array__())
    return pd.Series(pd.arrays.ArrowExtensionArray(floats), index=value.index, name=value.name)


def ratio(numerator: Any, denominator: Any) -> Any:
    if any(is_decimal(value) or isinstance(value, Decimal) for value in (numerator, denominator)):
        return to_float(numerator) / to_float(denominator)
    return numerator / denominator


def fixed_quotient(numerator: Any, denominator: Any) -> Any:
    if not (is_decimal(numerator) or is_decimal(denominator)):
        return numerator / denominator
    import pandas as pd
    import pyarrow as pa

    from benchbox.core.dataframe.fixed_quotient import divide_fixed, fixed_quotient_type

    dtype = pd.ArrowDtype(fixed_quotient_type())
    if is_lazy_frame(numerator):
        return numerator.map_partitions(fixed_quotient, denominator, meta=(numerator.name, dtype))
    values = divide_fixed(pa.array(numerator.array), pa.array(denominator.array))
    return pd.Series(values, index=numerator.index, name=numerator.name, dtype=dtype)


def stored_value_below_scaled_half(value: Any, scaled: Any, nearest: Any, decimals: int) -> Any:
    half = nearest - 0.5
    shifted = value * 2**decimals
    spread = shifted * _VELTKAMP_SPLITTER
    high = spread - (spread - shifted)
    low = shifted - high
    return (scaled == half) & ((high * 5**decimals - half) + low * 5**decimals < 0)


def round_double_half_up(values: Any, decimals: int) -> Any:
    scale = 10**decimals
    scaled = values * scale
    nearest = (scaled + 0.5) // 1
    below = stored_value_below_scaled_half(values, scaled, nearest, decimals).astype(nearest.dtype)
    return (nearest - below) / scale


def round_half_up(values: Any, decimals: int) -> Any:
    if not is_decimal(values):
        units = values * 10**decimals
        size = units.abs()
        noise = (size * _HALF_NOISE_RELATIVE).clip(lower=_HALF_NOISE_UNITS, upper=_HALF_NOISE_CEILING)
        whole = size // 1
        magnitude = whole + (size - whole >= 0.5 - noise).astype(size.dtype)
        return magnitude.where(units.fillna(0) >= 0, -magnitude) / 10**decimals
    if is_lazy_frame(values):
        return values.map_partitions(round_half_up, decimals)
    import pandas as pd
    import pyarrow as pa
    import pyarrow.compute as pc

    rounded = pc.round(pa.array(values.array), ndigits=decimals, round_mode="half_towards_infinity")
    return pd.Series(rounded, index=values.index, name=values.name, dtype=values.dtype)


def narrow_decimal(values: Any) -> Any:
    if not is_decimal(values) or values.dtype.pyarrow_dtype.precision <= _SQL_DECIMAL_DIGITS:
        return values
    import pandas as pd
    import pyarrow as pa

    return values.astype(pd.ArrowDtype(pa.decimal256(_SQL_DECIMAL_DIGITS, values.dtype.pyarrow_dtype.scale)))


def mean(values: Any, *, total: Any = None) -> Any:
    if not is_decimal(values):
        return values.mean()
    import pandas as pd

    total, count = materialize(values.sum() if total is None else total, values.count())
    return float(total) / count if count else pd.NA


def _is_pandas(values: Any) -> bool:
    return type(values).__module__.partition(".")[0] == "pandas"


def _group_codes(groups: Any) -> Any:
    return groups.ngroup().fillna(-1).to_numpy("int64")


def _reduce_by_code(groups: Any, function: str) -> Any:
    import pandas as pd
    import pyarrow as pa
    import pyarrow.compute as pc

    amounts = groups.obj
    rows = pa.table({"group": _group_codes(groups), "amount": pa.array(amounts.array)})
    reduced = rows.group_by("group").aggregate([("amount", function)]).sort_by("group")
    values = reduced.filter(pc.greater_equal(reduced["group"], 0))[f"amount_{function}"]
    if function == "sum":
        values = pc.fill_null(values, pa.scalar(Decimal(0), values.type))
    return pd.Series(pd.arrays.ArrowExtensionArray(values.cast(amounts.dtype.pyarrow_dtype)), name=amounts.name)


def exact_group_reduction(groups: Any, function: str) -> Any:
    values = _reduce_by_code(groups, function)
    sizes = groups.size()
    counts = sizes["size"] if sizes.ndim == 2 else sizes
    values.index = np.flatnonzero(counts.to_numpy())
    empty = Decimal(0) if function == "sum" else None
    return values.reindex(range(len(sizes)), fill_value=empty).set_axis(sizes.index)


@cache
def _lazy_exact_group_reduction(function: str) -> Any:
    import dask.dataframe as dd

    reduce = partial(exact_group_reduction, function=function)
    return dd.Aggregation(f"exact_{function}", chunk=reduce, agg=reduce)


def _group_totals(groups: Any, *, transform: bool = False) -> Any:
    if not _is_pandas(groups.obj):
        return groups.transform("sum") if transform else groups.sum()
    if not transform:
        return exact_group_reduction(groups, "sum")
    import pandas as pd

    totals = _reduce_by_code(groups, "sum").array
    return pd.Series(totals.take(_group_codes(groups), allow_fill=True), index=groups.obj.index)


def _named_aggregates(agg_spec: dict[str, Any]) -> dict[str, tuple[str, Any]]:
    return {name: spec if isinstance(spec, tuple) else (name, spec) for name, spec in agg_spec.items()}


def aggregate_groups(frame: Any, by: str | list[str], agg_spec: dict[str, Any], **kwargs: Any) -> Any:
    groups = frame.groupby(by, **kwargs)
    lazy = is_lazy_frame(frame)
    one_function_each = all(isinstance(spec, str | tuple) for spec in agg_spec.values())
    named = _named_aggregates(agg_spec) if one_function_each and (lazy or _is_pandas(frame)) else {}
    exact = {
        name: (column, function)
        for name, (column, function) in named.items()
        if isinstance(function, str) and function in _EXACT_REDUCTIONS and is_decimal(frame[column])
    }
    if exact and lazy:
        lazy_exact = {name: (column, _lazy_exact_group_reduction(how)) for name, (column, how) in exact.items()}
        return groups.agg(**{**named, **lazy_exact})
    if exact:
        placeholders = {name: (column, "size") for name, (column, _) in exact.items()}
        values = {name: exact_group_reduction(groups[column], how).array for name, (column, how) in exact.items()}
        return groups.agg(**{**named, **placeholders}).assign(**values)
    if any(isinstance(spec, tuple) for spec in agg_spec.values()):
        return groups.agg(**agg_spec)
    return groups.agg(agg_spec)


def _averages(totals: Any, counts: Any) -> Any:
    return to_float(totals) / counts.where(counts > 0)


def group_mean(groups: Any, *, transform: bool = False) -> Any:
    if not is_decimal(groups.sum() if is_lazy_frame(groups.obj) else groups.obj):
        return groups.transform("mean") if transform else groups.mean()
    if transform:
        return _averages(_group_totals(groups, transform=True), groups.transform("count"))
    return _averages(_group_totals(groups), groups.count())


def _deviations(totals: Any, squares: Any, counts: Any) -> Any:
    enough = counts.where(counts > 1)
    return (to_float(squares * counts - totals * totals) / enough / (enough - 1)) ** 0.5


def aggregate_exactly(frame: Any, agg_spec: dict[str, Any], aggregate: Callable[[Any, Any], Any]) -> Any:
    if not all(isinstance(spec, str | tuple) for spec in agg_spec.values()):
        return aggregate(frame, agg_spec)
    named = _named_aggregates(agg_spec)
    exact = {
        name: (column, function)
        for name, (column, function) in named.items()
        if function in ("mean", "std") and is_decimal(frame[column])
    }
    if not exact:
        return aggregate(frame, agg_spec)
    spec = dict(named)
    for name, (column, function) in exact.items():
        if function == "std":
            wide = frame[column].astype(loaded_decimal(frame[column].dtype.pyarrow_dtype))
            frame = frame.assign(**{f"__wide_{name}": wide, f"__square_{name}": wide * wide})
            column = f"__wide_{name}"
            spec[f"__square_{name}"] = (f"__square_{name}", "sum")
        spec[name] = (column, "sum")
        spec[f"__count_{name}"] = (column, "count")
    result = aggregate(frame, spec)
    values = {
        name: _deviations(result[name], result[f"__square_{name}"], result[f"__count_{name}"])
        if function == "std"
        else _averages(result[name], result[f"__count_{name}"])
        for name, (_, function) in exact.items()
    }
    return result.assign(**values).drop(columns=[name for name in spec if name not in named])


def to_units(values: Any) -> Any:
    if not is_decimal(values):
        return values
    if is_lazy_frame(values):
        return values.map_partitions(to_units, meta=(values.name, "int64[pyarrow]"))
    import pandas as pd
    import pyarrow as pa

    units = values * 10**values.dtype.pyarrow_dtype.scale
    try:
        return units.astype("int64[pyarrow]")
    except pa.ArrowInvalid:
        wide = [pd.NA if unit is pd.NA else int(unit) for unit in units.array]
        return pd.Series(wide, index=units.index, name=units.name, dtype=object)


def float_cents(amounts: Any) -> Any:
    return amounts if is_decimal(amounts) else (amounts * 100).round()


def from_float_cents(cents: Any, amounts: Any) -> Any:
    return cents if is_decimal(amounts) else cents.astype("Float64") / 100


def from_units(units: Any, dtype: Any) -> Any:
    import pandas as pd
    import pyarrow as pa

    wide = units.astype(pd.ArrowDtype(pa.decimal256(_SQL_DECIMAL_DIGITS, 0)))
    return (wide * Decimal(1).scaleb(-dtype.pyarrow_dtype.scale)).astype(dtype)


def _accumulate(values: Any, keys: Any, how: str) -> Any:
    if keys is None:
        return getattr(values, how)()
    return getattr(values.groupby(keys, sort=False), how)()


def _wide_accumulate(values: Any, codes: Any, present: Any, how: str) -> Any:
    import pandas as pd
    import pyarrow as pa

    step = operator.add if how == "cumsum" else max
    latest: dict[int, Decimal] = {}
    accumulated = []
    with localcontext(prec=_WIDEST_DECIMAL_DIGITS):
        for code, value, kept in zip(repeat(0) if codes is None else codes, values.array, present):
            if not kept:
                accumulated.append(None)
                continue
            latest[code] = step(latest[code], value) if code in latest else value
            accumulated.append(latest[code])
    exact = pa.array(accumulated, values.dtype.pyarrow_dtype)
    return pd.Series(pd.arrays.ArrowExtensionArray(exact), index=values.index, name=values.name)


def _fits_int64(units: Any, how: str) -> bool:
    import pandas as pd

    if units.dtype == object:
        return False
    if how == "cummax":
        return True
    lowest, highest = units.min(), units.max()
    return lowest is pd.NA or max(-int(lowest), int(highest)) * len(units) < 2**63


def _exact_accumulate(values: Any, keys: Any, how: str) -> Any:
    if not is_decimal(values):
        return _accumulate(values, keys, how)
    if is_lazy_frame(values):
        import dask.dataframe as dd

        single = [part if part is None else part.repartition(npartitions=1) for part in (values, keys)]
        return dd.map_partitions(_exact_accumulate, *single, how, meta=values._meta)
    units = to_units(values)
    present = values.notna()
    codes = None
    if keys is not None:
        codes = _group_codes(values.groupby(keys, sort=False))
        present = present & (codes >= 0)
    if not _fits_int64(units, how):
        return _wide_accumulate(values, codes, present, how)
    return from_units(_accumulate(units, codes, how), values.dtype).where(present)


def running_total(values: Any, keys: Any = None) -> Any:
    return _exact_accumulate(values, keys, "cumsum")


def running_max(values: Any, keys: Any) -> Any:
    return _exact_accumulate(values, keys, "cummax")


def window_sums(values: Any, starts: Any) -> Any:
    import pandas as pd

    running = running_total(values)
    before = (running - values).iloc[starts]
    return running - pd.Series(before.array, index=values.index)


def is_top_revenue(revenue: Any, top: Any) -> Any:
    if is_decimal(revenue) or isinstance(top, Decimal):
        return revenue == top
    return revenue > top - _HALF_REVENUE_UNIT


def grouped_agg(frame: Any, keys: list[str], *, dropna: bool = True, **aggregates: tuple[str, Any]) -> Any:
    return aggregate_exactly(
        frame, aggregates, lambda source, spec: aggregate_groups(source, keys, spec, as_index=False, dropna=dropna)
    )


def loaded_decimal(kind: Any) -> Any:
    import pandas as pd
    import pyarrow as pa

    digits = max(kind.precision, min(kind.precision + _DIGITS_FOR_LARGE_SUMS, _PRODUCT_SAFE_DIGITS))
    return pd.ArrowDtype(pa.decimal256(digits, kind.scale))


def decimals_to_float(frame: Any) -> Any:
    floats = {name: to_float(frame[name]).astype("float64") for name in frame.columns if is_decimal(frame[name])}
    return frame.assign(**floats) if floats else frame
