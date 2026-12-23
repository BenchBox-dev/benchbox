from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd
import pyarrow as pa

from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.platforms.dataframe import pandas_family_expr as ex
from benchbox.platforms.dataframe.pandas_family_expr import PandasAggregate, PandasExpr

NATIVE_FAMILY = "pandas"
Merge = Callable[[pd.DataFrame, pd.DataFrame], pd.DataFrame]


class PandasEngine:
    name = "pandas"

    def from_arrow(self, table: pa.Table) -> pd.DataFrame:
        return table.to_pandas(types_mapper=pd.ArrowDtype)

    def to_arrow(self, frame: pd.DataFrame) -> pa.Table:
        return pa.Table.from_pandas(frame, preserve_index=False)

    def columns(self, frame: pd.DataFrame) -> list[str]:
        return list(frame.columns)

    def count(self, frame: pd.DataFrame) -> int:
        return len(frame)

    def single(self, frame: pd.DataFrame) -> pd.DataFrame:
        return frame

    def rowwise(self, frame: pd.DataFrame, apply: Callable[[pd.DataFrame], pd.DataFrame]) -> pd.DataFrame:
        return apply(frame)

    def keyed(
        self, frame: pd.DataFrame, keys: Sequence[str], apply: Callable[[pd.DataFrame], pd.DataFrame]
    ) -> pd.DataFrame:
        return apply(frame)

    def paired(
        self,
        left: pd.DataFrame,
        right: pd.DataFrame,
        left_keys: Sequence[str],
        right_keys: Sequence[str],
        apply: Merge,
    ) -> pd.DataFrame:
        return apply(left, right)

    def broadcast(self, left: pd.DataFrame, right: pd.DataFrame, apply: Merge) -> pd.DataFrame:
        return apply(left, right)

    def stack(self, frames: Sequence[pd.DataFrame]) -> pd.DataFrame:
        return pd.concat(frames, ignore_index=True)


class DaskEngine:
    name = "dask"

    def __init__(self, partitions: int = 4) -> None:
        self.partitions = partitions

    def from_arrow(self, table: pa.Table) -> Any:
        import dask
        import dask.dataframe as dd

        frame = table.to_pandas(types_mapper=pd.ArrowDtype)
        with dask.config.set({"dataframe.convert-string": False}):
            return dd.from_pandas(frame, npartitions=max(1, min(self.partitions, len(frame))))

    def to_arrow(self, frame: Any) -> pa.Table:
        return pa.Table.from_pandas(frame.compute().reset_index(drop=True), preserve_index=False)

    def columns(self, frame: Any) -> list[str]:
        return list(frame.columns)

    def count(self, frame: Any) -> int:
        return len(frame)

    def single(self, frame: pd.DataFrame) -> Any:
        return self.from_arrow(pa.Table.from_pandas(frame, preserve_index=False))

    def rowwise(self, frame: Any, apply: Callable[[pd.DataFrame], pd.DataFrame]) -> Any:
        return frame.map_partitions(apply, meta=apply(frame._meta))

    def keyed(self, frame: Any, keys: Sequence[str], apply: Callable[[pd.DataFrame], pd.DataFrame]) -> Any:
        placed = frame.shuffle(on=list(keys), npartitions=self.partitions) if keys else frame.repartition(npartitions=1)
        return placed.map_partitions(apply, meta=apply(frame._meta))

    def paired(self, left: Any, right: Any, left_keys: Sequence[str], right_keys: Sequence[str], apply: Merge) -> Any:
        import dask.dataframe as dd

        left_placed = left.shuffle(on=list(left_keys), npartitions=self.partitions)
        right_placed = right.shuffle(on=list(right_keys), npartitions=self.partitions)
        return dd.map_partitions(apply, left_placed, right_placed, meta=apply(left._meta, right._meta))

    def broadcast(self, left: Any, right: Any, apply: Merge) -> Any:
        small = right.repartition(npartitions=1).to_delayed()[0]
        return left.map_partitions(apply, small, meta=apply(left._meta, right._meta))

    def stack(self, frames: Sequence[Any]) -> Any:
        import dask.dataframe as dd

        return dd.concat(list(frames), ignore_index=True)


Engine = PandasEngine | DaskEngine


def to_type(values: pd.Series) -> pa.DataType:
    return values.dtype.pyarrow_dtype


def _names(items: Sequence[Any]) -> list[str]:
    return [item if isinstance(item, str) else item.name for item in items]


def _flatten(items: Sequence[Any]) -> list[Any]:
    return [part for item in items for part in (item if isinstance(item, (list, tuple)) else [item])]


def _expression(item: Any) -> PandasExpr:
    return ex.column(item) if isinstance(item, str) else item


def _windows(exprs: Sequence[PandasExpr]) -> tuple[str, ...] | None:
    keys = {expr.partition_by for expr in exprs if expr.partition_by is not None}
    if len(keys) > 1:
        raise NotImplementedError("one projection cannot mix windows with different partition keys")
    return next(iter(keys)) if keys else None


def _project(exprs: Sequence[PandasExpr], base: bool) -> Callable[[pd.DataFrame], pd.DataFrame]:
    def apply(frame: pd.DataFrame) -> pd.DataFrame:
        frame = frame.reset_index(drop=True)
        computed = {expr.name: expr.evaluate(frame) for expr in exprs}
        return frame.assign(**computed) if base else pd.DataFrame(computed, index=frame.index)

    return apply


def _filtered(condition: PandasExpr) -> Callable[[pd.DataFrame], pd.DataFrame]:
    def apply(frame: pd.DataFrame) -> pd.DataFrame:
        frame = frame.reset_index(drop=True)
        keep = condition.evaluate(frame).fillna(False).astype(bool)
        return frame[keep].reset_index(drop=True)

    return apply


def _merge(left_on: list[str], right_on: list[str], how: str, suffix: str) -> Merge:
    def apply(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
        left, right = left.reset_index(drop=True), right.reset_index(drop=True)
        if how == "cross":
            return left.merge(right, how="cross", suffixes=("", suffix))
        probe = right.dropna(subset=right_on)
        if how in ("semi", "anti"):
            keys = probe[right_on].drop_duplicates()
            tagged = left.merge(
                keys, how="left", left_on=left_on, right_on=right_on, indicator=True, suffixes=("", suffix)
            )
            kept = tagged["_merge"] == ("both" if how == "semi" else "left_only")
            return (
                tagged[kept]
                .drop(columns=["_merge", *[c for c in right_on if c not in left_on and c in tagged.columns]])
                .reset_index(drop=True)
            )
        base = left.dropna(subset=left_on) if how == "inner" else left
        merged = base.merge(probe, how=how, left_on=left_on, right_on=right_on, suffixes=("", suffix))
        return merged.drop(columns=[c for c in right_on if c not in left_on]).reset_index(drop=True)

    return apply


@dataclass(frozen=True)
class PandasFamilyFrame:
    native: Any
    engine: Engine

    @property
    def columns(self) -> list[str]:
        return self.engine.columns(self.native)

    def _wrap(self, native: Any) -> PandasFamilyFrame:
        return PandasFamilyFrame(native, self.engine)

    def _reduced(self, exprs: Sequence[PandasExpr]) -> PandasFamilyFrame:
        one = pd.DataFrame(index=range(1))
        one.attrs["rows"] = self.engine.count(self.native)
        return self._wrap(self.engine.single(_project(exprs, False)(one)))

    def _total(self, aggregates: Sequence[PandasAggregate]) -> PandasFamilyFrame:
        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.reset_index(drop=True)
            columns = {}
            for aggregate in aggregates:
                values = aggregate.source.evaluate(frame)
                reduced = ex.arrow_series(
                    pa.array([getattr(values, aggregate.kind)() if values.notna().any() else None], to_type(values)),
                    pd.RangeIndex(1),
                )
                for finish in aggregate.finish:
                    reduced = finish(reduced)
                columns[aggregate.name] = reduced
            return pd.DataFrame(columns)

        return self._wrap(self.engine.keyed(self.native, [], apply))

    def _evaluate(self, exprs: Sequence[PandasExpr], base: bool) -> PandasFamilyFrame:
        if exprs and all(isinstance(expr, PandasAggregate) for expr in exprs):
            return self._total(exprs)
        if any(expr.counts_rows for expr in exprs):
            return self._reduced(exprs)
        apply = _project(exprs, base)
        keys = _windows(exprs)
        run = self.engine.rowwise(self.native, apply) if keys is None else self.engine.keyed(self.native, keys, apply)
        return self._wrap(run)

    def select(self, *items: Any) -> PandasFamilyFrame:
        return self._evaluate([_expression(item) for item in _flatten(items)], base=False)

    def with_columns(self, *items: Any) -> PandasFamilyFrame:
        return self._evaluate([_expression(item) for item in _flatten(items)], base=True)

    def filter(self, condition: PandasExpr) -> PandasFamilyFrame:
        if condition.partition_by is not None:
            raise NotImplementedError("filter cannot evaluate a window expression")
        return self._wrap(self.engine.rowwise(self.native, _filtered(condition)))

    def unique(self) -> PandasFamilyFrame:
        return self.distinct()

    def distinct(self) -> PandasFamilyFrame:
        apply = lambda frame: frame.drop_duplicates().reset_index(drop=True)
        return self._wrap(self.engine.keyed(self.native, self.columns, apply))

    def join(
        self,
        other: PandasFamilyFrame,
        left_on: str | Sequence[str] | None = None,
        right_on: str | Sequence[str] | None = None,
        on: str | Sequence[str] | None = None,
        how: str = "inner",
        suffix: str = "_right",
    ) -> PandasFamilyFrame:
        if how == "cross":
            return self._wrap(self.engine.broadcast(self.native, other.native, _merge([], [], how, suffix)))
        left_keys = [on] if isinstance(on, str) else list(on or ([left_on] if isinstance(left_on, str) else left_on))
        right_keys = left_keys if on is not None else ([right_on] if isinstance(right_on, str) else list(right_on))
        left, right = self._aligned(other, left_keys, right_keys)
        apply = _merge(left_keys, right_keys, how, suffix)
        return self._wrap(self.engine.paired(left.native, right.native, left_keys, right_keys, apply))

    def _types(self) -> dict[str, pa.DataType]:
        return {name: dtype.pyarrow_dtype for name, dtype in self.native.dtypes.items()}

    def _aligned(
        self, other: PandasFamilyFrame, left_keys: Sequence[str], right_keys: Sequence[str]
    ) -> tuple[PandasFamilyFrame, PandasFamilyFrame]:
        left_types, right_types = self._types(), other._types()
        widened = {
            (left_name, right_name): ex.common_type(left_types[left_name], right_types[right_name])
            for left_name, right_name in zip(left_keys, right_keys, strict=True)
        }
        left, right = self, other
        for (left_name, right_name), target in widened.items():
            if left_types[left_name] != target:
                left = left.with_columns(ex.column(left_name).cast(target).alias(left_name))
            if right_types[right_name] != target:
                right = right.with_columns(ex.column(right_name).cast(target).alias(right_name))
        return left, right

    def group_by(self, *keys: str) -> PandasGroupBy:
        return PandasGroupBy(self, list(keys))

    def with_calendar_window(
        self,
        *,
        partition_by: Sequence[str],
        order_by: str,
        months: int,
        aggregates: Mapping[str, CalendarAggregate],
    ) -> PandasFamilyFrame:
        spec = {name: (aggregate.kind, aggregate.column) for name, aggregate in aggregates.items()}

        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            return ex.calendar_window(frame.reset_index(drop=True), partition_by, order_by, months, spec)

        return self._wrap(self.engine.keyed(self.native, partition_by, apply))


@dataclass(frozen=True)
class PandasGroupBy:
    frame: PandasFamilyFrame
    keys: list[str]

    def agg(self, *aggregates: PandasAggregate) -> PandasFamilyFrame:
        keys = self.keys

        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.reset_index(drop=True)
            inputs = {f"__agg_{i}": a.source.evaluate(frame) for i, a in enumerate(aggregates)}
            grouped = pd.DataFrame({**{key: frame[key] for key in keys}, **inputs}).groupby(
                keys, dropna=False, sort=False
            )
            columns = {}
            for i, aggregate in enumerate(aggregates):
                source = f"__agg_{i}"
                reduced = getattr(grouped[source], aggregate.kind)()
                result = reduced.where(grouped[source].count() > 0)
                for finish in aggregate.finish:
                    result = finish(result)
                columns[aggregate.name] = result
            return pd.DataFrame(columns).reset_index()

        return self.frame._wrap(self.frame.engine.keyed(self.frame.native, keys, apply))


class PandasEtlContext:
    family = NATIVE_FAMILY

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._tables: dict[str, Any] = {}

    def snapshot(self) -> PandasEtlContext:
        view = PandasEtlContext(self._engine)
        view._tables = dict(self._tables)
        return view

    def register_table(self, name: str, df: Any) -> None:
        self._tables[name.lower()] = df

    def get_table(self, name: str) -> PandasFamilyFrame:
        try:
            return PandasFamilyFrame(self._tables[name.lower()], self._engine)
        except KeyError:
            raise KeyError(
                f"Table '{name}' not found. Available tables: {', '.join(sorted(self._tables)) or 'none'}"
            ) from None

    def list_tables(self) -> list[str]:
        return sorted(self._tables)

    def col(self, name: str) -> PandasExpr:
        return ex.column(name)

    def lit(self, value: Any) -> PandasExpr:
        return ex.literal(value)

    def when(self, condition: PandasExpr) -> ex.PandasWhen:
        return ex.when(condition)

    def coalesce(self, *exprs: Any) -> PandasExpr:
        return ex.coalesce(*exprs)

    def least(self, *exprs: Any) -> PandasExpr:
        return ex.extreme("least", *exprs)

    def greatest(self, *exprs: Any) -> PandasExpr:
        return ex.extreme("greatest", *exprs)

    def len(self) -> PandasExpr:
        return ex.row_count()

    def concat(self, dataframes: Sequence[PandasFamilyFrame]) -> PandasFamilyFrame:
        return PandasFamilyFrame(self._engine.stack([frame.native for frame in dataframes]), self._engine)

    def cast_arrow_type(self, column: PandasExpr, arrow_type: pa.DataType) -> PandasExpr:
        return column.cast(arrow_type)

    def parse_text(self, column: PandasExpr, arrow_type: pa.DataType) -> PandasExpr:
        if pa.types.is_time(arrow_type):
            return column.str.to_time(arrow_type)
        return column.cast(arrow_type)

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PandasExpr:
        return ex.windowed(partition_by, lambda frame: ex.row_number(frame, order_by, partition_by))

    def ordered_lead(self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PandasExpr:
        return ex.windowed(partition_by, lambda frame: ex.lead(frame, column, order_by, partition_by))

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> PandasExpr:
        return ex.windowed(partition_by, lambda frame: ex.last_non_null(frame, column, order_by, partition_by))

    def from_arrow(self, table: pa.Table) -> PandasFamilyFrame:
        return PandasFamilyFrame(self._engine.from_arrow(table), self._engine)

    def to_arrow(self, frame: PandasFamilyFrame) -> pa.Table:
        return self._engine.to_arrow(frame.native)
