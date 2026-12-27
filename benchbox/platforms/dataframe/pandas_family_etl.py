from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.platforms.dataframe import pandas_family_expr as ex
from benchbox.platforms.dataframe.pandas_family_expr import PandasAggregate, PandasExpr

PartitionApply = Callable[[pd.DataFrame], pd.DataFrame]
MARKER = "__marker"


@dataclass(frozen=True)
class PandasFamilyFrame:
    native: Any
    context: PandasEtlContext

    @property
    def columns(self) -> list[str]:
        return list(self.native.columns)

    def _rowwise(self, apply: PartitionApply) -> PandasFamilyFrame:
        if self.context.partitions is None:
            return PandasFamilyFrame(apply(self.native), self.context)
        return PandasFamilyFrame(self.native.map_partitions(apply, meta=apply(self.native._meta)), self.context)

    def _keyed(self, keys: Sequence[str], apply: PartitionApply) -> PandasFamilyFrame:
        if self.context.partitions is None:
            return PandasFamilyFrame(apply(self.native), self.context)
        placed = (
            self._exchanged(self.native.shuffle(on=list(keys), npartitions=self.context.partitions))
            if keys
            else self.native.repartition(npartitions=1)
        )
        return PandasFamilyFrame(placed.map_partitions(apply, meta=apply(self.native._meta)), self.context)

    def _exchanged(self, native: Any) -> Any:
        return native if self.context.partitions is None else self.context.adapter.restore_declared_types(native)

    def _project(self, items: Sequence[Any], keep: bool) -> PandasFamilyFrame:
        exprs = [ex.column(item) if isinstance(item, str) else item for item in items]
        if any(isinstance(expr, PandasAggregate) for expr in exprs):
            return self._totals(exprs)
        partitions = {expr.partition_by for expr in exprs if expr.partition_by is not None}
        if len(partitions) > 1:
            raise NotImplementedError("one projection cannot mix windows with different partition keys")

        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.reset_index(drop=True)
            computed = {expr.name: expr.evaluate(frame) for expr in exprs}
            return frame.assign(**computed) if keep else pd.DataFrame(computed, index=frame.index)

        return self._keyed(partitions.pop(), apply) if partitions else self._rowwise(apply)

    def _totals(self, items: Sequence[PandasAggregate | PandasExpr]) -> PandasFamilyFrame:
        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.reset_index(drop=True)
            one = pd.DataFrame(index=pd.RangeIndex(1))
            computed = {}
            for item in items:
                if not isinstance(item, PandasAggregate):
                    computed[item.name] = item.evaluate(one)
                    continue
                values = item.source.evaluate(frame)
                if item.kind == "len":
                    total = pa.array([len(values)])
                else:
                    best = getattr(values, item.kind)() if values.notna().any() else None
                    total = pa.array([best], values.dtype.pyarrow_dtype)
                reduced = ex.arrow_series(total, one.index)
                for finish in item.finish:
                    reduced = finish(reduced)
                computed[item.name] = reduced
            return pd.DataFrame(computed)

        return self._keyed([], apply)

    def select(self, *items: Any) -> PandasFamilyFrame:
        return self._project(items, keep=False)

    def with_columns(self, *items: Any) -> PandasFamilyFrame:
        return self._project(items, keep=True)

    def filter(self, condition: PandasExpr) -> PandasFamilyFrame:
        if condition.partition_by is not None:
            raise NotImplementedError("filter cannot evaluate a window expression on the pandas family")

        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.reset_index(drop=True)
            return frame[condition.evaluate(frame).fillna(False).astype(bool)].reset_index(drop=True)

        return self._rowwise(apply)

    def distinct(self) -> PandasFamilyFrame:
        return PandasFamilyFrame(self._exchanged(self.native.drop_duplicates()), self.context)

    unique = distinct

    def join(
        self,
        other: PandasFamilyFrame,
        left_on: str | Sequence[str] | None = None,
        right_on: str | Sequence[str] | None = None,
        on: str | Sequence[str] | None = None,
        how: str = "inner",
    ) -> PandasFamilyFrame:
        bounded = {} if self.context.partitions is None else {"npartitions": self.context.partitions}
        merge = partial(self.native.merge, **bounded)
        if how == "cross":
            one = ex.literal(1).alias(MARKER)
            left, right = self.with_columns(one), other.with_columns(one)
            joined = left.native.merge(right.native, on=MARKER, **bounded)
            return PandasFamilyFrame(self._exchanged(joined), self.context)._drop([MARKER])
        left_keys = [on or left_on] if isinstance(on or left_on, str) else list(on or left_on)
        right_keys = left_keys if on else [right_on] if isinstance(right_on, str) else list(right_on)
        for key in right_keys:
            other = other.filter(ex.column(key).is_not_null())
        if how not in ("semi", "anti"):
            joined = self._exchanged(merge(other.native, left_on=left_keys, right_on=right_keys, how=how))
            return PandasFamilyFrame(joined, self.context)._drop([k for k in right_keys if k not in left_keys])
        matches = other.select(*[ex.column(r).alias(k) for r, k in zip(right_keys, left_keys, strict=True)])
        matches = matches.distinct().with_columns(ex.literal(True).alias(MARKER))
        marked = self._exchanged(merge(matches.native, on=left_keys, how="left"))
        found = ex.column(MARKER).is_not_null() if how == "semi" else ex.column(MARKER).is_null()
        return PandasFamilyFrame(marked, self.context).filter(found)._drop([MARKER])

    def _drop(self, names: Sequence[str]) -> PandasFamilyFrame:
        return self._rowwise(lambda frame: frame.drop(columns=list(names)).reset_index(drop=True))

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
        return self._keyed(
            partition_by,
            lambda frame: ex.calendar_window(frame.reset_index(drop=True), partition_by, order_by, months, spec),
        )


@dataclass(frozen=True)
class PandasGroupBy:
    frame: PandasFamilyFrame
    keys: list[str]

    def agg(self, *aggregates: PandasAggregate) -> PandasFamilyFrame:
        keys = self.keys

        def apply(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.reset_index(drop=True)
            inputs = {aggregate.name: aggregate.source.evaluate(frame) for aggregate in aggregates}
            grouped = frame[keys].assign(**inputs).groupby(keys, dropna=False, sort=False)
            columns = {}
            for aggregate in aggregates:
                values = grouped[aggregate.name]
                result = getattr(values, aggregate.kind)().where(values.count() > 0)
                for finish in aggregate.finish:
                    result = finish(result)
                columns[aggregate.name] = result
            return pd.DataFrame(columns).reset_index()

        return self.frame._keyed(keys, apply)


class PandasEtlContext:
    family = "pandas"

    def __init__(self, adapter: Any, partitions: int | None = None) -> None:
        self.adapter = adapter
        self.partitions = partitions
        self._tables: dict[str, Any] = {}

    def snapshot(self) -> PandasEtlContext:
        view = copy.copy(self)
        view._tables = dict(self._tables)
        return view

    def register_table(self, name: str, df: Any) -> None:
        self._tables[name.lower()] = df

    def get_table(self, name: str) -> PandasFamilyFrame:
        return PandasFamilyFrame(self._tables[name.lower()], self)

    def list_tables(self) -> list[str]:
        return sorted(self._tables)

    def col(self, name: str) -> PandasExpr:
        return ex.column(name)

    def lit(self, value: Any) -> PandasExpr:
        return ex.literal(value)

    def when(self, condition: PandasExpr) -> ex.PandasWhen:
        return ex.PandasWhen(condition)

    def coalesce(self, *exprs: Any) -> PandasExpr:
        return ex.combine(pc.coalesce, exprs)

    def least(self, *exprs: Any) -> PandasExpr:
        return ex.combine(partial(pc.min_element_wise, skip_nulls=True), exprs)

    def greatest(self, *exprs: Any) -> PandasExpr:
        return ex.combine(partial(pc.max_element_wise, skip_nulls=True), exprs)

    def len(self) -> PandasAggregate:
        return PandasAggregate("len", ex.literal(0), "len")

    def concat(self, dataframes: Sequence[PandasFamilyFrame]) -> PandasFamilyFrame:
        return PandasFamilyFrame(self.adapter.concat([frame.native for frame in dataframes]), self)

    def cast_arrow_type(self, column: PandasExpr, arrow_type: pa.DataType) -> PandasExpr:
        return column.cast(arrow_type)

    def parse_text(self, column: PandasExpr, arrow_type: pa.DataType) -> PandasExpr:
        return column.str.to_time(arrow_type) if pa.types.is_time(arrow_type) else column.cast(arrow_type)

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PandasExpr:
        return PandasExpr(lambda frame: ex.row_number(frame, order_by, partition_by), None, tuple(partition_by))

    def ordered_lead(self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PandasExpr:
        return PandasExpr(lambda frame: ex.lead(frame, column, order_by, partition_by), None, tuple(partition_by))

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> PandasExpr:
        return PandasExpr(
            lambda frame: ex.last_non_null(frame, column, order_by, partition_by), None, tuple(partition_by)
        )

    def from_arrow(self, table: pa.Table) -> PandasFamilyFrame:
        frame = table.to_pandas(types_mapper=pd.ArrowDtype)
        if self.partitions is not None:
            import dask
            import dask.dataframe as dd

            with dask.config.set({"dataframe.convert-string": False}):
                frame = dd.from_pandas(frame, npartitions=max(1, min(self.partitions, len(frame))))
        return PandasFamilyFrame(frame, self)

    def to_arrow(self, frame: PandasFamilyFrame) -> pa.Table:
        return self.to_arrow_all([frame])[0]

    def to_arrow_all(self, frames: Sequence[PandasFamilyFrame | None]) -> list[pa.Table | None]:
        natives = [frame.native for frame in frames if frame is not None]
        if self.partitions is not None:
            natives = self.adapter.compute_all(natives)
        computed = iter(natives)
        return [
            None if frame is None else pa.Table.from_pandas(next(computed), preserve_index=False) for frame in frames
        ]
