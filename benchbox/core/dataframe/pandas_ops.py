from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from functools import cache, partial
from typing import Any

import numpy as np

_DIGITS_FOR_LARGE_SUMS = 8
_PRODUCT_SAFE_DIGITS = 15
_SQL_DECIMAL_DIGITS = 38
_FLOAT_NOISE_DIGITS = 6
_HALF_REVENUE_UNIT = 0.00005
_EXACT_REDUCTIONS = ("sum", "min", "max")
_COMBINED_BY = {"sum": "sum", "min": "min", "max": "max", "count": "sum", "size": "sum"}


def is_lazy_frame(value: Any) -> bool:
    return hasattr(type(value), "npartitions") or hasattr(value, "npartitions")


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
        (values,) = dask.compute(result.tolist())
        return pd.Series(values, index=result.index, name=result.name) if result.dtype == object else result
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


def to_float(value: Any) -> Any:
    if is_decimal(value):
        import pandas as pd
        import pyarrow as pa

        return value.astype(pd.ArrowDtype(pa.string())).astype("float64[pyarrow]")
    return float(value) if isinstance(value, Decimal) else value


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


def round_half_up(values: Any, decimals: int) -> Any:
    if not is_decimal(values):
        units = (values * 10**decimals).round(_FLOAT_NOISE_DIGITS)
        magnitude = (units.abs() + 0.5) // 1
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


def _partial_groups(part: Any, by: list[str], named: dict[str, tuple[str, Any]], **kwargs: Any) -> Any:
    return aggregate_groups(part, by, named, **kwargs).reset_index()


def _can_combine(by: list[str], named: dict[str, tuple[str, Any]]) -> bool:
    functions = [function for _, function in named.values()]
    return not set(by) & set(named) and all(isinstance(how, str) and how in _COMBINED_BY for how in functions)


def _combine_partitions(frame: Any, by: list[str], named: dict[str, tuple[str, Any]], **kwargs: Any) -> Any:
    columns = list(dict.fromkeys([*by, *(column for column, _ in named.values())]))
    combined = {name: (name, _COMBINED_BY[function]) for name, (_, function) in named.items()}
    return frame[columns].reduction(
        chunk=_partial_groups,
        combine=_partial_groups,
        aggregate=aggregate_groups,
        meta=aggregate_groups(frame._meta[columns], by, named, **kwargs),
        chunk_kwargs={"by": by, "named": named, **kwargs},
        combine_kwargs={"by": by, "named": combined, **kwargs},
        aggregate_kwargs={"by": by, "agg_spec": combined, **kwargs},
    )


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
    keys = [by] if isinstance(by, str) else list(by)
    if exact and lazy and _can_combine(keys, named):
        return _combine_partitions(frame, keys, named, **kwargs)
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
    decimals = {column for column, _ in named.values() if is_decimal(frame[column])}
    lazy = is_lazy_frame(frame)
    exact = {
        name: (column, function)
        for name, (column, function) in named.items()
        if decimals
        and (function == "mean" and (lazy or column in decimals) or function == "std" and column in decimals)
    }
    if not exact:
        return aggregate(frame, agg_spec)
    spec = dict(named)
    for name, (column, function) in exact.items():
        if function == "std":
            wide = wide_decimal(frame[column])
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
    return (values * 10**values.dtype.pyarrow_dtype.scale).astype("int64[pyarrow]")


def float_cents(amounts: Any) -> Any:
    return amounts if is_decimal(amounts) else (amounts * 100).round()


def from_float_cents(cents: Any, amounts: Any) -> Any:
    return cents if is_decimal(amounts) else cents.astype("Float64") / 100


def from_units(units: Any, dtype: Any) -> Any:
    import pandas as pd
    import pyarrow as pa

    wide = units.astype(pd.ArrowDtype(pa.decimal256(19, 0)))
    return (wide * Decimal(1).scaleb(-dtype.pyarrow_dtype.scale)).astype(dtype)


def _accumulate(values: Any, keys: Any, how: str) -> Any:
    if keys is None:
        return getattr(values, how)()
    return getattr(values.groupby(keys, sort=False), how)()


def _exact_accumulate(values: Any, keys: Any, how: str) -> Any:
    if not is_decimal(values):
        return _accumulate(values, keys, how)
    totals = _accumulate(to_units(values.fillna(Decimal(0))), keys, how)
    return from_units(totals, values.dtype).where(values.notna())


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


def grouped_agg(frame: Any, keys: list[str], **aggregates: tuple[str, Any]) -> Any:
    return aggregate_exactly(
        frame, aggregates, lambda source, spec: aggregate_groups(source, keys, spec, as_index=False)
    )


def loaded_decimal(kind: Any, *, for_products: bool = False) -> Any:
    import pandas as pd
    import pyarrow as pa

    digits = max(kind.precision, min(kind.precision + _DIGITS_FOR_LARGE_SUMS, _PRODUCT_SAFE_DIGITS))
    storage = pa.decimal256 if for_products or digits > _SQL_DECIMAL_DIGITS else pa.decimal128
    return pd.ArrowDtype(storage(digits, kind.scale))


def wide_decimal(values: Any) -> Any:
    if not is_decimal(values):
        return values
    return values.astype(loaded_decimal(values.dtype.pyarrow_dtype, for_products=True))


def cast_columns(frame: Any, types: dict[str, Any]) -> Any:
    if is_lazy_frame(frame):
        return frame.assign(**{name: frame[name].astype(dtype) for name, dtype in types.items()}) if types else frame
    return frame.astype(types) if types else frame


def widen_decimals(frame: Any) -> Any:
    decimals = {name: dtype for name, dtype in frame.dtypes.items() if is_decimal(frame[name])}
    types = {name: loaded_decimal(dtype.pyarrow_dtype) for name, dtype in decimals.items()}
    return cast_columns(frame, {name: dtype for name, dtype in types.items() if dtype != decimals[name]})
