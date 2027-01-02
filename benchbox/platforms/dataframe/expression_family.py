# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import dataclasses
import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from benchbox.core.dataframe.context import DataFrameContextImpl
from benchbox.core.dataframe.engine import SPARK_ENGINES, DataFrameEngine
from benchbox.core.dataframe.profiling import (
    MemoryTracker,
    QueryExecutionProfile,
    QueryProfileContext,
    capture_query_plan,
    redact_plan_local_paths,
)
from benchbox.core.dataframe.query import DataFrameQuery
from benchbox.core.dataframe.tuning import DataFrameTuningConfiguration
from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.core.errors import PlanCaptureError
from benchbox.core.manifest.file_headers import table_file_headers
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY, RequestLedger, outside_query_timer
from benchbox.platforms.dataframe._result_helpers import (
    build_success_result_dict,
    dataframe_result_bytes,
)
from benchbox.platforms.dataframe.benchmark_mixin import BenchmarkExecutionMixin
from benchbox.platforms.dataframe.datafusion_identifiers import datafusion_column as df_col
from benchbox.platforms.dataframe.shared_loading import (
    decimal_arrow_types,
    declared_arrow_types,
    declared_string_columns,
    declared_table_types,
    declared_temporal_columns,
    resolve_dataframe_csv_dialect,
)
from benchbox.platforms.dataframe.tuning_mixin import TuningConfigurableMixin
from benchbox.platforms.dataframe.unified_frame import (
    UnifiedExpr,
    UnifiedLazyFrame,
    UnifiedWhen,
    _defer_operation,
    exact_average,
)
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.hive_paths import hive_partition_keys, require_hive_parquet_support

if TYPE_CHECKING:
    import pyarrow as pa

logger = logging.getLogger(__name__)

DF = TypeVar("DF")
LazyDF = TypeVar("LazyDF")
Expr = TypeVar("Expr")


class ExpressionFamilyContext(DataFrameContextImpl[DF], Generic[DF, Expr]):
    def __init__(self, adapter: ExpressionFamilyAdapter[DF, LazyDF, Expr]) -> None:
        super().__init__(platform=adapter.platform_name, family="expression")
        self._adapter = adapter

    def get_table(self, name: str) -> UnifiedLazyFrame:
        native_df = super().get_table(name)
        return UnifiedLazyFrame(native_df, self._adapter)

    def col(self, name: str) -> UnifiedExpr:
        return UnifiedExpr(self._adapter.col(name))

    def lit(self, value: Any) -> UnifiedExpr:
        if isinstance(value, UnifiedExpr):
            return value
        is_string = isinstance(value, str)
        return UnifiedExpr(self._adapter.lit(value), _is_string_literal=is_string, _literal_value=value)

    def least(self, *exprs: Any) -> UnifiedExpr:
        return self._horizontal_extreme("least", *exprs)

    def greatest(self, *exprs: Any) -> UnifiedExpr:
        return self._horizontal_extreme("greatest", *exprs)

    @_defer_operation
    def _horizontal_extreme(self, operation: str, *exprs: Any) -> UnifiedExpr:
        columns = [self.lit(expr).native for expr in exprs]
        if len(columns) == 1:
            return UnifiedExpr(columns[0])
        if self._adapter.platform_name in SPARK_ENGINES:
            from pyspark.sql import functions as spark_f

            return UnifiedExpr(getattr(spark_f, operation)(*columns))
        if self._adapter.platform_name == DataFrameEngine.DATAFUSION:
            from datafusion import functions as df_f

            return UnifiedExpr(getattr(df_f, operation)(*columns))
        import polars as pl

        extreme = pl.min_horizontal if operation == "least" else pl.max_horizontal
        return UnifiedExpr(extreme(*columns))

    def element(self) -> UnifiedExpr:
        return UnifiedExpr(self._adapter.element())

    def date_sub(self, column: Expr, days: int) -> Expr:
        if self._adapter.platform_name in SPARK_ENGINES and isinstance(column, UnifiedExpr):
            return UnifiedExpr(self._adapter.date_sub(column._expr, days))
        return self._adapter.date_sub(column, days)

    def date_add(self, column: Expr, days: int) -> Expr:
        if self._adapter.platform_name in SPARK_ENGINES and isinstance(column, UnifiedExpr):
            return UnifiedExpr(self._adapter.date_add(column._expr, days))
        return self._adapter.date_add(column, days)

    def cast_date(self, column: Expr) -> Expr:
        return self._adapter.cast_date(column)

    def cast_string(self, column: Expr) -> Expr:
        return self._adapter.cast_string(column)

    def window_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        return self._adapter.window_rank(order_by, partition_by)

    def window_row_number(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        return self._adapter.window_row_number(order_by, partition_by)

    def window_dense_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        return self._adapter.window_dense_rank(order_by, partition_by)

    def window_sum(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        return self._adapter.window_sum(column, partition_by, order_by)

    def window_avg(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        return exact_average(
            self._adapter.col(column),
            UnifiedExpr(self._adapter.window_avg(column, partition_by, order_by)),
            UnifiedExpr(self._adapter.window_sum(column, partition_by, order_by)),
            UnifiedExpr(self._adapter.window_count(column, partition_by, order_by)),
        )

    def window_count(
        self,
        column: str | None = None,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        return self._adapter.window_count(column, partition_by, order_by)

    def window_min(self, column: str, partition_by: list[str] | None = None) -> Expr:
        return self._adapter.window_min(column, partition_by)

    def window_max(self, column: str, partition_by: list[str] | None = None) -> Expr:
        return self._adapter.window_max(column, partition_by)

    def window_lag(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        return self._adapter.window_lag(column, offset, partition_by, order_by)

    def window_lead(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        return self._adapter.window_lead(column, offset, partition_by, order_by)

    def window_ntile(
        self,
        n: int,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        return self._adapter.window_ntile(n, order_by, partition_by)

    def window_percent_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        return self._adapter.window_percent_rank(order_by, partition_by)

    def window_cume_dist(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        return self._adapter.window_cume_dist(order_by, partition_by)

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> UnifiedExpr:
        return UnifiedExpr(self._adapter.ordered_row_number(order_by, partition_by))

    def ordered_lead(self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> UnifiedExpr:
        return UnifiedExpr(self._adapter.ordered_lead(column, order_by, partition_by))

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> UnifiedExpr:
        return UnifiedExpr(self._adapter.ordered_last_non_null(column, order_by, partition_by))

    def cast_arrow_type(self, column: Any, arrow_type: Any) -> UnifiedExpr:
        native = column.native if isinstance(column, UnifiedExpr) else column
        return UnifiedExpr(self._adapter.cast_arrow_type(native, arrow_type))

    def parse_text(self, column: Any, arrow_type: Any) -> UnifiedExpr:
        native = column.native if isinstance(column, UnifiedExpr) else column
        return UnifiedExpr(self._adapter.parse_text(native, arrow_type))

    def from_arrow(self, table: Any) -> UnifiedLazyFrame:
        return UnifiedLazyFrame(self._adapter.arrow_to_native(table), self._adapter)

    def to_arrow(self, frame: Any) -> Any:
        native = frame.native if isinstance(frame, UnifiedLazyFrame) else frame
        return self._adapter.native_to_arrow(native)

    def union_all(self, *dataframes: LazyDF) -> LazyDF:
        return cast(LazyDF, self._adapter.union_all(*dataframes))

    def rename_columns(self, df: LazyDF, mapping: dict[str, str]) -> LazyDF:
        return cast(LazyDF, self._adapter.rename_columns(df, mapping))

    @_defer_operation
    def when(self, condition: Any) -> UnifiedWhen:
        cond = condition._expr if isinstance(condition, UnifiedExpr) else condition

        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            return UnifiedWhen(cond, platform="PySpark")

        if platform == "DataFusion":
            return UnifiedWhen(cond, platform="DataFusion")

        import polars as pl

        return UnifiedWhen(pl.when(cond), platform="Polars")

    def concat(self, dataframes: list[Any]) -> UnifiedLazyFrame:
        native_dfs = [df.native if isinstance(df, UnifiedLazyFrame) else df for df in dataframes]

        result = self._adapter.concat_dataframes(native_dfs)
        return UnifiedLazyFrame(result, self._adapter)

    @_defer_operation
    def struct(self, *columns: Any) -> UnifiedExpr:
        platform = self._adapter.platform_name

        native_cols = []
        for c in columns:
            if isinstance(c, UnifiedExpr):
                native_cols.append(c._expr)
            elif isinstance(c, str):
                native_cols.append(self._adapter.col(c))
            else:
                native_cols.append(c)

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.struct(*native_cols))

        if platform == "DataFusion":
            from datafusion import functions as df_f

            name_pairs = []
            for c in native_cols:
                field_name = c.schema_name()
                if c.variant_name() == "Alias":
                    inner = c.rex_call_operands()[0]
                    name_pairs.append((field_name, inner))
                else:
                    name_pairs.append((field_name, c))
            return UnifiedExpr(df_f.named_struct(name_pairs))

        import polars as pl

        return UnifiedExpr(pl.struct(*native_cols))

    @_defer_operation
    def map_from_arrays(self, keys: Any, values: Any) -> UnifiedExpr:
        platform = self._adapter.platform_name

        def native(column: Any) -> Any:
            if isinstance(column, UnifiedExpr):
                return column._expr
            if isinstance(column, str):
                return self._adapter.col(column)
            return column

        native_keys, native_values = native(keys), native(values)

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.map_from_arrays(native_keys, native_values))

        if platform == "DataFusion":
            return UnifiedExpr(self._adapter.session_ctx.udf("map")(native_keys, native_values))

        raise NotImplementedError("map_from_arrays not supported on Polars (no native Map dtype)")

    def scalar(self, df: LazyDF, column: str | None = None) -> Any:
        native_df = df.native if isinstance(df, UnifiedLazyFrame) else df
        return self._adapter.scalar(native_df, column)

    def scalar_to_df(self, data: dict[str, Any]) -> UnifiedLazyFrame:
        native_df = self._adapter.scalar_to_df(data)
        return UnifiedLazyFrame(native_df, self._adapter)

    def count(self, column: str | None = None) -> UnifiedExpr:
        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            if column:
                return UnifiedExpr(F.count(column))
            return UnifiedExpr(F.count(F.lit(1)))

        if platform == "DataFusion":
            from datafusion import functions as df_f, lit as df_lit

            if column:
                return UnifiedExpr(df_f.count(df_col(column)))
            return UnifiedExpr(df_f.count(df_lit(1)))

        import polars as pl

        if column:
            return UnifiedExpr(pl.count(column))
        return UnifiedExpr(pl.len())

    def len(self) -> UnifiedExpr:
        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.count(F.lit(1)))

        if platform == "DataFusion":
            from datafusion import functions as df_f, lit as df_lit

            return UnifiedExpr(df_f.count(df_lit(1)))

        import polars as pl

        return UnifiedExpr(pl.len())

    def sum(self, column: str) -> UnifiedExpr:
        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.sum(column))

        if platform == "DataFusion":
            from datafusion import functions as df_f

            return UnifiedExpr(df_f.sum(df_col(column)))

        import polars as pl

        return UnifiedExpr(pl.sum(column))

    def mean(self, column: str) -> UnifiedExpr:
        return UnifiedExpr(self._adapter.col(column)).mean()

    def std(self, column: str) -> UnifiedExpr:
        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.stddev(column))

        if platform == "DataFusion":
            from datafusion import functions as df_f

            return UnifiedExpr(df_f.stddev(df_col(column)))

        import polars as pl

        return UnifiedExpr(pl.std(column))

    def max_(self, column: str) -> UnifiedExpr:
        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.max(column))

        if platform == "DataFusion":
            from datafusion import functions as df_f

            return UnifiedExpr(df_f.max(df_col(column)))

        import polars as pl

        return UnifiedExpr(pl.max(column))

    @_defer_operation
    def coalesce(self, *exprs: Any) -> UnifiedExpr:
        platform = self._adapter.platform_name

        unwrapped = []
        for e in exprs:
            if isinstance(e, UnifiedExpr):
                unwrapped.append(e._expr)
            elif isinstance(e, str):
                if platform in SPARK_ENGINES:
                    from pyspark.sql import functions as F

                    unwrapped.append(F.col(e))
                elif platform == "DataFusion":
                    unwrapped.append(df_col(e))
                else:
                    import polars as pl

                    unwrapped.append(pl.col(e))
            else:
                unwrapped.append(e)

        if platform in SPARK_ENGINES:
            from pyspark.sql import functions as F

            return UnifiedExpr(F.coalesce(*unwrapped))

        if platform == "DataFusion":
            from datafusion import functions as df_f

            return UnifiedExpr(df_f.coalesce(*unwrapped))

        import polars as pl

        return UnifiedExpr(pl.coalesce(*unwrapped))

    def create_dataframe(self, data: dict[str, list]) -> UnifiedLazyFrame:
        platform = self._adapter.platform_name

        if platform in SPARK_ENGINES:
            from pyspark.sql.types import NullType, StructField, StructType, _infer_type

            spark = self._adapter._spark
            keys = list(data.keys())
            num_rows = len(data[keys[0]]) if keys else 0
            fields = []
            for k in keys:
                first = next((v for v in data[k] if v is not None), None)
                fields.append(StructField(k, NullType() if first is None else _infer_type(first), True))
            rows = [tuple(data[k][i] for k in keys) for i in range(num_rows)]
            df = spark.createDataFrame(rows, schema=StructType(fields))
            return UnifiedLazyFrame(df, self._adapter)

        if platform == "DataFusion":
            import pyarrow as pa

            table = pa.table(data)

            import uuid

            temp_name = f"_temp_df_{uuid.uuid4().hex[:8]}"
            self._adapter.session_ctx.register_record_batches(temp_name, [table.to_batches()])
            df = self._adapter.session_ctx.table(temp_name)
            return UnifiedLazyFrame(df, self._adapter)

        import polars as pl

        return UnifiedLazyFrame(pl.DataFrame(data).lazy(), self._adapter)


class ExpressionFamilyAdapter(BenchmarkExecutionMixin, TuningConfigurableMixin, ABC, Generic[DF, LazyDF, Expr]):
    timing_method = TIMING_METHOD_QUERY_ONLY
    reads_declared_column_types = False

    def __init__(
        self,
        working_dir: str | Path | None = None,
        verbose: bool = False,
        very_verbose: bool = False,
        tuning_config: DataFrameTuningConfiguration | None = None,
    ) -> None:
        self.working_dir = Path(working_dir) if working_dir else Path.cwd()
        self.verbose = verbose
        self.very_verbose = very_verbose
        self.table_mode = "native"
        self.platform_config: dict[str, Any] = {}
        self._context: ExpressionFamilyContext[DF, Expr] | None = None

        self._init_tuning(tuning_config)

    @property
    @abstractmethod
    def platform_name(self) -> str:
        pass

    @property
    def family(self) -> str:
        return "expression"

    def _build_ctas_sort_sql(self, table_name: str, sort_columns: list[Any]) -> None:
        return None

    @abstractmethod
    def col(self, name: str) -> Expr:
        pass

    @abstractmethod
    def lit(self, value: Any) -> Expr:
        pass

    def element(self) -> Expr:
        raise NotImplementedError(f"element() not supported on {self.platform_name}")

    @abstractmethod
    def date_sub(self, column: Expr, days: int) -> Expr:
        pass

    @abstractmethod
    def date_add(self, column: Expr, days: int) -> Expr:
        pass

    @abstractmethod
    def cast_date(self, column: Expr) -> Expr:
        pass

    @abstractmethod
    def cast_string(self, column: Expr) -> Expr:
        pass

    @abstractmethod
    def read_csv(
        self,
        path: Path,
        *,
        delimiter: str = ",",
        has_header: bool = True,
        column_names: list[str] | None = None,
        null_marker: str | None = None,
        string_columns: list[str] | None = None,
        temporal_columns: dict[str, str] | None = None,
        column_types: dict[str, pa.DataType] | None = None,
    ) -> LazyDF:
        pass

    @abstractmethod
    def read_parquet(self, path: Path) -> LazyDF:
        pass

    @abstractmethod
    def collect(self, df: LazyDF) -> DF:
        pass

    @abstractmethod
    def get_row_count(self, df: DF | LazyDF) -> int:
        pass

    @abstractmethod
    def scalar(self, df: DF | LazyDF, column: str | None = None) -> Any:
        pass

    @abstractmethod
    def scalar_to_df(self, data: dict[str, Any]) -> DF | LazyDF:
        pass

    @abstractmethod
    def window_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_row_number(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_dense_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_sum(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_avg(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_count(
        self,
        column: str | None = None,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_min(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> Expr:
        pass

    @abstractmethod
    def window_max(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> Expr:
        pass

    def window_lag(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement window_lag")

    def window_lead(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement window_lead")

    def window_ntile(
        self,
        n: int,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement window_ntile")

    def window_percent_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement window_percent_rank")

    def window_cume_dist(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement window_cume_dist")

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement ordered_row_number")

    def ordered_lead(self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement ordered_lead")

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement ordered_last_non_null")

    def with_calendar_window(
        self,
        df: LazyDF,
        *,
        partition_by: Sequence[str],
        order_by: str,
        months: int,
        aggregates: Mapping[str, CalendarAggregate],
    ) -> LazyDF:
        raise NotImplementedError(f"{type(self).__name__} does not implement with_calendar_window")

    def cast_arrow_type(self, column: Expr, arrow_type: Any) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement cast_arrow_type")

    def parse_text(self, column: Expr, arrow_type: Any) -> Expr:
        raise NotImplementedError(f"{type(self).__name__} does not implement parse_text")

    def arrow_to_native(self, table: Any) -> LazyDF:
        raise NotImplementedError(f"{type(self).__name__} does not implement arrow_to_native")

    def native_to_arrow(self, df: LazyDF) -> Any:
        raise NotImplementedError(f"{type(self).__name__} does not implement native_to_arrow")

    def union_all(self, *dataframes: LazyDF) -> LazyDF:
        if not dataframes:
            raise ValueError("At least one DataFrame required for union")
        result: Any = dataframes[0]
        for df in dataframes[1:]:
            result = result.union(df)
        return result

    @abstractmethod
    def rename_columns(self, df: LazyDF, mapping: dict[str, str]) -> LazyDF:
        pass

    def create_context(self) -> ExpressionFamilyContext[DF, Expr]:
        self._context = ExpressionFamilyContext(self)
        return self._context

    def get_context(self) -> ExpressionFamilyContext[DF, Expr]:
        if self._context is None:
            return self.create_context()
        return self._context

    def load_table(
        self,
        ctx: ExpressionFamilyContext[DF, Expr],
        table_name: str,
        file_paths: list[Path],
        column_names: list[str] | None = None,
        delimiter: str | None = None,
        format_hint: str | None = None,
        *,
        data_source: Any | None = None,
        benchmark: Any | None = None,
    ) -> int:
        format_type = self._resolve_load_format(table_name, file_paths, format_hint)
        first_file = file_paths[0]
        row_count = None

        if format_type == "parquet":
            if hive_partition_keys(first_file):
                df = self._load_hive_parquet_files(file_paths, declared_table_types(benchmark, table_name))
            else:
                df = self._load_parquet_files(file_paths)
        else:
            effective_delimiter = delimiter or ("|" if format_type == "tbl" else ",")
            has_header = format_type == "csv" and delimiter is None

            null_marker, has_header = resolve_dataframe_csv_dialect(
                data_source=data_source,
                table_name=table_name,
                first_file=first_file,
                benchmark=benchmark,
                format_type=format_type,
                default_has_header=has_header,
            )
            string_columns = declared_string_columns(benchmark, table_name, column_names)
            temporal_columns = declared_temporal_columns(benchmark, table_name, column_names)
            column_types = declared_arrow_types(benchmark, table_name, column_names)
            decimal_columns = decimal_arrow_types(column_types)

            df = self._load_csv_files(
                file_paths,
                delimiter=effective_delimiter,
                has_header=has_header,
                column_names=column_names,
                null_marker=null_marker,
                string_columns=string_columns,
                temporal_columns=temporal_columns,
                column_types=column_types if self.reads_declared_column_types else decimal_columns,
                file_headers=table_file_headers(data_source, table_name),
            )
            if decimal_columns or self._has_unchecked_columns(df):
                row_count = self._count_loaded_text_rows(df, decimal_columns)
                df = self._type_amounts(df, decimal_columns, checked=False)

        ctx.register_table(table_name, df)
        if row_count is None:
            row_count = self.get_row_count(df)
        self._log_verbose(f"Loaded table {table_name}: {row_count:,} rows")

        return row_count

    def load_tables_from_data_source(
        self,
        ctx: ExpressionFamilyContext[DF, Expr],
        data_dir: Path,
        schema_info: dict[str, dict] | None = None,
    ) -> dict[str, int]:
        from benchbox.platforms.dataframe.shared_loading import load_tables_from_data_source_impl

        return load_tables_from_data_source_impl(self, ctx, data_dir, schema_info)

    def execute_query(
        self,
        ctx: ExpressionFamilyContext[DF, Expr],
        query: DataFrameQuery,
        query_id: str | None = None,
    ) -> dict[str, Any]:
        qid = query_id or query.query_id
        self._log_verbose(f"Executing query {qid}: {query.query_name}")

        ledger = RequestLedger()
        start_time = mono_time()

        try:
            impl = query.get_impl_for_family("expression")
            if impl is None:
                raise ValueError(f"Query '{qid}' has no expression implementation")

            ledger.add_request()
            result_df = impl(ctx)

            if isinstance(result_df, UnifiedLazyFrame):
                result_df = result_df.native

            lazy_result = result_df
            if hasattr(result_df, "collect"):
                result_df = self.collect(result_df)

            if self.timing_method < TIMING_METHOD_QUERY_ONLY:
                row_count = self.get_row_count(result_df)
                first_row = self._get_first_row(result_df)
                execution_time = elapsed_seconds(start_time)
            else:
                execution_time = elapsed_seconds(start_time)
                with outside_query_timer():
                    row_count = self.get_row_count(result_df)
                    first_row = self._get_first_row(result_df)
            result = self._build_query_success_result(qid, execution_time, row_count, first_row, ledger, result_df)
            self._record_engine_observation(result, lazy_result)
            return result

        except Exception as e:
            return self._build_dataframe_query_failure(qid, elapsed_seconds(start_time), e, logger)

    def execute_query_profiled(
        self,
        ctx: ExpressionFamilyContext[DF, Expr],
        query: DataFrameQuery,
        query_id: str | None = None,
        *,
        track_memory: bool = True,
        capture_plan: bool = True,
        memory_sample_interval_ms: int = 50,
    ) -> tuple[dict[str, Any], QueryExecutionProfile]:
        qid = query_id or query.query_id
        self._log_verbose(f"Executing query {qid} with profiling: {query.query_name}")

        profile_ctx = QueryProfileContext(qid, self.platform_name)

        plan_capture_error: str | None = None

        memory_tracker: MemoryTracker | None = None
        if track_memory:
            memory_tracker = MemoryTracker(sample_interval_ms=memory_sample_interval_ms)
            memory_tracker.start()

        ledger = RequestLedger()
        profile_ctx._start_time = mono_time()

        try:
            impl = query.get_impl_for_family("expression")
            if impl is None:
                raise ValueError(f"Query '{qid}' has no expression implementation")

            profile_ctx.start_planning()
            ledger.add_request()
            lazy_result = impl(ctx)
            profile_ctx.end_planning()

            if isinstance(lazy_result, UnifiedLazyFrame):
                lazy_result = lazy_result.native

            profile_ctx.start_collect()
            result_df = self.collect(lazy_result) if hasattr(lazy_result, "collect") else lazy_result
            profile_ctx.end_collect()

            if capture_plan:
                profile_ctx.start_plan_capture()
                try:
                    plan = capture_query_plan(lazy_result, self.platform_name)
                    if plan:
                        profile_ctx.set_query_plan(
                            redact_plan_local_paths(plan, (self.working_dir, *getattr(self, "plan_local_roots", ())))
                        )
                except Exception as e:
                    plan_capture_error = str(e)
                    self._record_dataframe_plan_capture_failure(qid, plan_capture_error, reason="explain_failed")
                    if getattr(self, "strict_plan_capture", False):
                        raise PlanCaptureError(
                            reason="capture_error",
                            platform=self.platform_name,
                            query_id=str(qid),
                            details=plan_capture_error,
                        ) from e
                finally:
                    profile_ctx.end_plan_capture()

            timed_profile = profile_ctx.get_profile()
            execution_time = timed_profile.execution_time_ms / 1000.0

            row_count, first_row = self._measure_profiled_result(profile_ctx, memory_tracker, result_df)

            profile = dataclasses.replace(profile_ctx.get_profile(), execution_time_ms=timed_profile.execution_time_ms)

            self._log_verbose(
                f"Query {qid} completed in {execution_time:.3f}s, "
                f"planning={profile.planning_time_ms:.1f}ms, "
                f"collect={profile.collect_time_ms:.1f}ms, "
                f"rows={row_count}"
            )

            result_dict = build_success_result_dict(
                query_id=qid,
                execution_time_seconds=execution_time,
                row_count=row_count,
                first_row=first_row,
                request_count=ledger.count,
                result_bytes=dataframe_result_bytes(result_df),
            )
            if plan_capture_error is not None:
                result_dict["plan_capture_error"] = plan_capture_error
            self._record_engine_observation(result_dict, lazy_result)

            return result_dict, profile

        except PlanCaptureError:
            if memory_tracker is not None:
                memory_tracker.stop()
            raise
        except Exception as e:
            if memory_tracker is not None:
                memory_tracker.stop()

            profile = profile_ctx.get_profile()
            execution_time = profile.execution_time_ms / 1000.0
            return self._build_dataframe_query_failure(qid, execution_time, e, logger), profile

    def _load_hive_parquet_files(self, file_paths: list[Path], column_types: dict[str, str]) -> LazyDF:
        require_hive_parquet_support(self.platform_name, {file_paths[0].parts[-2]: file_paths})
        return self._load_parquet_files(file_paths)

    def _load_parquet_files(self, file_paths: list[Path]) -> LazyDF:
        if len(file_paths) == 1:
            return self.read_parquet(file_paths[0])

        dfs = [self.read_parquet(f) for f in file_paths]
        return self._concat_dataframes(dfs)

    def _load_csv_files(
        self,
        file_paths: list[Path],
        delimiter: str,
        has_header: bool,
        column_names: list[str] | None,
        null_marker: str | None = None,
        string_columns: list[str] | None = None,
        temporal_columns: dict[str, str] | None = None,
        column_types: Mapping[str, pa.DataType] | None = None,
        file_headers: Mapping[str, bool] | None = None,
    ) -> LazyDF:
        read_kwargs: dict[str, Any] = {
            "delimiter": delimiter,
            "column_names": column_names,
            "null_marker": null_marker,
        }
        if string_columns:
            read_kwargs["string_columns"] = string_columns
        if temporal_columns:
            read_kwargs["temporal_columns"] = temporal_columns
        if column_types:
            read_kwargs["column_types"] = column_types
        read_kwargs.update(self._deferred_check_options(decimal_arrow_types(column_types or {})))

        file_headers = file_headers or {}
        dfs = [self.read_csv(f, has_header=file_headers.get(f.name, has_header), **read_kwargs) for f in file_paths]
        return dfs[0] if len(dfs) == 1 else self._concat_dataframes(dfs)

    def _deferred_check_options(self, decimal_columns: Mapping[str, pa.DataType]) -> dict[str, Any]:
        return {"amounts_as_text": True} if decimal_columns else {}

    def _has_unchecked_columns(self, df: LazyDF) -> bool:
        return False

    def _count_loaded_text_rows(self, df: LazyDF, decimal_columns: Mapping[str, pa.DataType]) -> int | None:
        return None

    def _type_amounts(self, df: LazyDF, decimal_columns: Mapping[str, pa.DataType], *, checked: bool) -> LazyDF:
        return df

    def concat_dataframes(self, dfs: list[LazyDF]) -> LazyDF:
        return self._concat_dataframes(dfs)

    def _concat_dataframes(self, dfs: list[LazyDF]) -> LazyDF:
        if len(dfs) == 1:
            return dfs[0]

        raise NotImplementedError(f"{type(self).__name__} does not implement _concat_dataframes")

    def _get_first_row(self, df: DF) -> tuple | None:
        return None

    def _log_verbose(self, message: str) -> None:
        if self.verbose:
            logger.info(message)

    def _log_very_verbose(self, message: str) -> None:
        if self.very_verbose:
            logger.debug(message)
