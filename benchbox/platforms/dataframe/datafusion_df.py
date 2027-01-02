# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    import datafusion
    import pyarrow as pa
    from datafusion import RuntimeEnvBuilder, SessionConfig, SessionContext, WindowFrame, functions as f, lit
    from datafusion.common import NullTreatment
    from datafusion.expr import Window

    DATAFUSION_DF_AVAILABLE = True
except ImportError:
    datafusion = None
    SessionContext = None
    WindowFrame = None
    NullTreatment = None
    RuntimeEnvBuilder = None
    SessionConfig = None
    Window = None
    lit = None
    f = None
    pa = None
    DATAFUSION_DF_AVAILABLE = False

from benchbox.core.dataframe.tuning import DataFrameTuningConfiguration
from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.adapter import DriverIsolationCapability
from benchbox.platforms.dataframe.datafusion_identifiers import datafusion_column as col, datafusion_identifier
from benchbox.platforms.dataframe.expression_family import (
    ExpressionFamilyAdapter,
)
from benchbox.platforms.dataframe.shared_loading import (
    decimal_text_pattern,
    delimited_width,
    dialect_preserves_empty_strings,
)
from benchbox.utils.file_format import TRAILING_DUMMY_COLUMN, detect_compression

if TYPE_CHECKING:
    import pyarrow as pa

logger = logging.getLogger(__name__)

_VALIDATION_BATCH_ROWS = 2048

if DATAFUSION_DF_AVAILABLE:
    DataFusionDF = pa.Table
    DataFusionLazyDF = "DFDataFrame"
    DataFusionExpr = "DFExpr"
else:
    DataFusionDF = Any
    DataFusionLazyDF = Any
    DataFusionExpr = Any


class DataFusionDataFrameAdapter(ExpressionFamilyAdapter[DataFusionDF, DataFusionLazyDF, DataFusionExpr]):
    driver_isolation_capability = DriverIsolationCapability.SUPPORTED
    supports_dataframe_throughput = True
    reads_declared_column_types = True

    def tpch_refresh_backend(self) -> Any:
        from benchbox.platforms.dataframe.tpch_refresh_backends import DataFusionRefreshBackend

        return DataFusionRefreshBackend(self)

    def __init__(
        self,
        working_dir: str | Path | None = None,
        verbose: bool = False,
        very_verbose: bool = False,
        tuning_config: DataFrameTuningConfiguration | None = None,
        target_partitions: int | None = None,
        repartition_joins: bool = True,
        parquet_pushdown: bool = True,
        batch_size: int = 8192,
        memory_limit: str | int | None = None,
        temp_dir: str | Path | None = None,
        allow_third_party_extensions: bool = False,
    ) -> None:
        if not DATAFUSION_DF_AVAILABLE:
            raise ImportError("DataFusion not installed. Install with: pip install datafusion pyarrow")

        super().__init__(
            working_dir=working_dir,
            verbose=verbose,
            very_verbose=very_verbose,
            tuning_config=tuning_config,
        )

        self._target_partitions = target_partitions or os.cpu_count() or 4
        self._repartition_joins = repartition_joins
        self._parquet_pushdown = parquet_pushdown
        self._batch_size = batch_size
        self._memory_limit = memory_limit
        self._temp_dir = str(temp_dir) if temp_dir else None
        self.allow_third_party_extensions = bool(allow_third_party_extensions)
        if memory_limit is not None:
            self._parse_memory_limit(memory_limit)

        self._session_ctx: SessionContext | None = None

        self._validate_and_apply_tuning()

    def _apply_tuning(self) -> None:
        config = self._tuning_config

        if config.parallelism.thread_count is not None:
            self._target_partitions = config.parallelism.thread_count
            self._log_verbose(f"Set target_partitions={self._target_partitions}")

        if config.execution.streaming_mode:
            self._log_verbose("Note: DataFusion streaming mode is per-query, not global")

        if config.memory.chunk_size is not None:
            self._batch_size = config.memory.chunk_size
            self._log_verbose(f"Set batch_size={self._batch_size}")

    @property
    def platform_name(self) -> str:
        return "DataFusion"

    def tpcdi_hooks(self) -> Any:
        from benchbox.core.tpcdi.hooks import DataFrameTPCDIHooks

        return DataFrameTPCDIHooks("datafusion")

    @property
    def session_ctx(self) -> SessionContext:
        if self._session_ctx is None:
            self._session_ctx = self._create_session_context()
        return self._session_ctx

    def _create_session_context(self) -> SessionContext:
        runtime = self._configure_runtime_environment()
        config = SessionConfig().with_target_partitions(self._target_partitions)
        if self._repartition_joins:
            config = config.with_repartition_joins(True)
        if self._parquet_pushdown:
            config = config.with_parquet_pruning(True)
        config = config.with_repartition_aggregations(True).with_repartition_windows(True)
        ctx = SessionContext(config.with_batch_size(self._batch_size), runtime)

        tuning = self._tuning_config
        if tuning.parallelism.thread_count is not None:
            self._record_runtime_tuning(f"target_partitions={self._target_partitions}")
        if tuning.memory.chunk_size is not None:
            self._record_runtime_tuning(f"batch_size={self._batch_size}")

        config_parts = [
            f"partitions={self._target_partitions}",
            f"batch_size={self._batch_size}",
        ]
        if self._memory_limit:
            config_parts.append(f"memory={self._memory_limit}")
        if self._repartition_joins:
            config_parts.append("repartition_joins=on")
        if self._parquet_pushdown:
            config_parts.append("parquet_pushdown=on")

        self._log_verbose(f"DataFusion context created: {', '.join(config_parts)}")

        return ctx

    def _configure_runtime_environment(self) -> Any:
        builder = RuntimeEnvBuilder()

        if self._memory_limit is not None:
            memory_bytes = self._parse_memory_limit(self._memory_limit)
            builder = builder.with_fair_spill_pool(memory_bytes)
            self._log_verbose(f"Configured fair spill pool: {self._memory_limit} ({memory_bytes:,} bytes)")

        if not self._temp_dir:
            self._log_verbose("Enabled disk spilling (using system temp dir)")
            return builder.with_disk_manager_os()

        try:
            Path(self._temp_dir).mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise ConfigurationError(f"DataFusion temp_dir {self._temp_dir!r} cannot be used: {error}") from error
        self._log_verbose(f"Enabled disk spilling (temp dir: {self._temp_dir})")
        return builder.with_disk_manager_specified(self._temp_dir)

    def _parse_memory_limit(self, memory_limit: str | int) -> int:
        number = str(memory_limit).upper().strip().removesuffix("B")
        scale = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}.get(number[-1:])

        try:
            size = int(float(number[:-1]) * scale) if scale else int(number)
        except (ValueError, OverflowError):
            size = 0
        if size <= 0:
            raise ConfigurationError(
                f"Invalid DataFusion memory_limit {memory_limit!r}: "
                "use a positive size such as '16GB', '512MB' or '64KB', or a number of bytes"
            )
        return size

    def col(self, name: str) -> DataFusionExpr:
        return col(name)

    def lit(self, value: Any) -> DataFusionExpr:
        if type(value).__name__ == "Expr" and "datafusion" in type(value).__module__:
            return value
        return lit(value)

    def date_sub(self, column: DataFusionExpr, days: int) -> DataFusionExpr:
        interval = pa.scalar((0, days, 0), type=pa.month_day_nano_interval())
        return column - lit(interval)

    def date_add(self, column: DataFusionExpr, days: int) -> DataFusionExpr:
        interval = pa.scalar((0, days, 0), type=pa.month_day_nano_interval())
        return column + lit(interval)

    def cast_date(self, column: DataFusionExpr) -> DataFusionExpr:
        return column.cast(pa.date32())

    def cast_string(self, column: DataFusionExpr) -> DataFusionExpr:
        return column.cast(pa.utf8())

    def sum(self, column: str) -> DataFusionExpr:
        return f.sum(col(column))

    def mean(self, column: str) -> DataFusionExpr:
        return f.avg(col(column))

    def count(self, column: str | None = None) -> DataFusionExpr:
        if column:
            return f.count(col(column))
        return f.count(lit(1))

    def min(self, column: str) -> DataFusionExpr:
        return f.min(col(column))

    def max(self, column: str) -> DataFusionExpr:
        return f.max(col(column))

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
        amounts_as_text: bool = False,
    ) -> DataFusionLazyDF:
        path = Path(path)
        uri = path.absolute().as_uri()
        options: dict[str, Any] = {
            "has_header": has_header,
            "delimiter": delimiter,
            "file_extension": "",
            "file_compression_type": detect_compression(path),
        }
        declared_names = list(column_names or [])
        strings = set(string_columns or [])
        declared_types = column_types or {}
        width = delimited_width(path, delimiter) if declared_names else None
        typed_names = declared_names[: width or 0]
        if width and all(name in declared_types or name in strings for name in typed_names):
            extra_names = [f"{TRAILING_DUMMY_COLUMN}{i}" for i in range(width - len(typed_names))]
            names = typed_names + extra_names
            inferred_types = [pa.string()] * len(names)
        else:
            sampled = self.session_ctx.read_csv(uri, **options)
            inferred = sampled.schema()
            if not len(inferred):
                return sampled
            names = declared_names[: len(inferred)] + inferred.names[len(declared_names) :]
            inferred_types = [pa.string() if pa.types.is_null(field.type) else field.type for field in inferred]
        targets = [
            pa.string() if name in strings else declared_types.get(name, inferred_type)
            for name, inferred_type in zip(names, inferred_types)
        ]
        read_as_text = [bool(null_marker) or pa.types.is_decimal(target) for target in targets]
        schema = pa.schema(
            [(name, pa.string() if text else target) for name, target, text in zip(names, targets, read_as_text)]
        )
        source = self.session_ctx.read_csv(uri, schema=schema, **options)

        preserve_empty_strings = dialect_preserves_empty_strings(null_marker)
        columns = []
        for name, target, text in zip(names[: len(declared_names) or None], targets, read_as_text):
            value = col(name)
            if preserve_empty_strings and name in strings:
                value = f.coalesce(value, lit(""))
            if null_marker:
                value = f.nullif(value, lit(null_marker))
            if text and not pa.types.is_string(target) and not pa.types.is_decimal(target):
                value = value.cast(target)
            columns.append(value.alias(name))
        frame = source.select(*columns)
        amounts = {name: target for name, target in zip(names, targets) if pa.types.is_decimal(target)}
        if amounts_as_text or not amounts:
            return frame
        return self._type_amounts(frame, amounts, checked=True)

    def _type_amounts(
        self, df: DataFusionLazyDF, decimal_columns: Mapping[str, pa.DataType], *, checked: bool
    ) -> DataFusionLazyDF:
        columns = []
        for name in df.schema().names:
            value = col(name)
            target = decimal_columns.get(name)
            if target is not None:
                if checked:
                    accepted = f.regexp_like(value, lit(decimal_text_pattern(target.scale)))
                    refused = f.concat(lit("invalid decimal: "), value)
                    value = f.when(~accepted, refused).otherwise(value)
                value = value.cast(target).alias(name)
            columns.append(value)
        return df.select(*columns)

    def read_parquet(self, path: Path) -> DataFusionLazyDF:
        return self.session_ctx.read_parquet(path.absolute().as_uri(), file_extension="")

    def collect(self, df: DataFusionLazyDF) -> DataFusionDF:
        batches = df.collect()
        if not batches:
            return pa.table({})

        return pa.Table.from_batches(batches)

    def get_row_count(self, df: DataFusionLazyDF | DataFusionDF) -> int:
        if isinstance(df, pa.Table):
            return df.num_rows

        return df.count()

    def _count_loaded_text_rows(self, df: DataFusionLazyDF, decimal_columns: Mapping[str, pa.DataType]) -> int:
        config = SessionConfig().with_target_partitions(self._target_partitions)
        config = config.with_batch_size(_VALIDATION_BATCH_ROWS)
        session = SessionContext(config, self._configure_runtime_environment())
        amounts = [f.count(col(name)).alias(f"amount_count_{i}") for i, name in enumerate(decimal_columns)]
        checked = self._type_amounts(df, decimal_columns, checked=True)
        text = session.create_dataframe_from_logical_plan(checked.logical_plan())
        counts = text.aggregate([], [f.count(lit(1)).alias("row_count"), *amounts])
        return pa.Table.from_batches(counts.collect()).column("row_count")[0].as_py()

    def scalar(self, df: DataFusionLazyDF | DataFusionDF, column: str | None = None) -> Any:
        if not isinstance(df, pa.Table):
            batches = df.collect()
            if not batches:
                raise ValueError("Cannot extract scalar from empty DataFrame")
            table = pa.Table.from_batches(batches)
        else:
            table = df

        if table.num_rows == 0:
            raise ValueError("Cannot extract scalar from empty DataFrame")
        if table.num_rows > 1:
            raise ValueError(f"Expected exactly one row, got {table.num_rows}")

        col_data = table.column(column) if column is not None else table.column(0)

        return col_data[0].as_py()

    def scalar_to_df(self, data: dict[str, Any]) -> DataFusionLazyDF:
        table = pa.table({k: [v] for k, v in data.items()})
        return self.session_ctx.from_arrow(table)

    def _datafusion_window_rank(
        self,
        rank_method: str,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return getattr(f, rank_method)().over(self._window(partition_by, order_by))

    def window_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return self._datafusion_window_rank("rank", order_by, partition_by)

    def window_row_number(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return self._datafusion_window_rank("row_number", order_by, partition_by)

    def window_dense_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return self._datafusion_window_rank("dense_rank", order_by, partition_by)

    def _build_order_exprs(
        self,
        order_by: list[tuple[str, bool]],
    ) -> list[DataFusionExpr]:
        order_exprs = []
        for col_name, ascending in order_by:
            expr = col(col_name)
            expr = expr.sort(ascending=ascending)
            order_exprs.append(expr)
        return order_exprs

    def _window(self, partition_by: list[str] | None, order_by: list[tuple[str, bool]] | None = None) -> Any:
        return Window(
            partition_by=[col(name) for name in partition_by or []] or None,
            order_by=self._build_order_exprs(order_by or []) or None,
        )

    def window_sum(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> DataFusionExpr:
        return f.sum(col(column)).over(self._window(partition_by, order_by))

    def window_avg(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> DataFusionExpr:
        return f.avg(col(column)).over(self._window(partition_by, order_by))

    def window_count(
        self,
        column: str | None = None,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> DataFusionExpr:
        count_expr = f.count(col(column)) if column else f.count(lit(1))
        return count_expr.over(self._window(partition_by, order_by))

    def window_min(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return f.min(col(column)).over(self._window(partition_by))

    def window_max(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return f.max(col(column)).over(self._window(partition_by))

    def window_lag(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> DataFusionExpr:
        return f.lag(col(column), offset).over(self._window(partition_by, order_by))

    def window_lead(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> DataFusionExpr:
        return f.lead(col(column), offset).over(self._window(partition_by, order_by))

    def window_ntile(
        self,
        n: int,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return f.ntile(n).over(self._window(partition_by, order_by))

    def window_percent_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return f.percent_rank().over(self._window(partition_by, order_by))

    def window_cume_dist(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> DataFusionExpr:
        return f.cume_dist().over(self._window(partition_by, order_by))

    @staticmethod
    def _ordered_window(order_by: Sequence[OrderKey], partition_by: Sequence[str], frame: Any = None) -> DataFusionExpr:
        return Window(
            partition_by=[col(name) for name in partition_by] or None,
            order_by=[
                col(key.column).sort(ascending=not key.descending, nulls_first=not key.nulls_last) for key in order_by
            ],
            window_frame=frame,
        )

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> DataFusionExpr:
        return f.row_number().over(self._ordered_window(order_by, partition_by))

    def ordered_lead(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> DataFusionExpr:
        return f.lead(col(column), 1).over(self._ordered_window(order_by, partition_by))

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> DataFusionExpr:
        window = self._ordered_window(order_by, partition_by, WindowFrame("rows", None, 0))
        return f.last_value(col(column), null_treatment=NullTreatment.IGNORE_NULLS).over(window)

    def with_calendar_window(
        self,
        df: DataFusionLazyDF,
        *,
        partition_by: Sequence[str],
        order_by: str,
        months: int,
        aggregates: Mapping[str, CalendarAggregate],
    ) -> DataFusionLazyDF:
        preceding = pa.scalar((months, -1, 0), type=pa.month_day_nano_interval())
        current = pa.scalar((0, 0, 0), type=pa.month_day_nano_interval())
        window = self._ordered_window([OrderKey(order_by)], partition_by, WindowFrame("range", preceding, current))
        return df.with_columns(
            *[
                getattr(f, aggregate.kind)(col(aggregate.column)).over(window).alias(name)
                for name, aggregate in aggregates.items()
            ]
        )

    def cast_arrow_type(self, column: DataFusionExpr, arrow_type: Any) -> DataFusionExpr:
        return column.cast(arrow_type)

    def parse_text(self, column: DataFusionExpr, arrow_type: Any) -> DataFusionExpr:
        return column.cast(arrow_type)

    def arrow_to_native(self, table: Any) -> DataFusionLazyDF:
        return self.session_ctx.from_arrow(table)

    def native_to_arrow(self, df: DataFusionLazyDF) -> Any:
        return df.to_arrow_table()

    def rename_columns(self, df: DataFusionLazyDF, mapping: dict[str, str]) -> DataFusionLazyDF:
        result = df
        schema_names = [field.name for field in result.schema()]
        for old_name, new_name in mapping.items():
            if old_name in schema_names:
                result = result.with_column_renamed(datafusion_identifier(old_name), new_name)
        return result

    def _concat_dataframes(self, dfs: list[DataFusionLazyDF]) -> DataFusionLazyDF:
        if len(dfs) == 1:
            return dfs[0]
        return self.union_all(*dfs)

    def _get_first_row(self, df: DataFusionDF) -> tuple | None:
        if isinstance(df, pa.Table):
            if df.num_rows == 0:
                return None
            row_dict = {col: df.column(col)[0].as_py() for col in df.column_names}
            return tuple(row_dict.values())

        table = self.collect(df)
        return self._get_first_row(table)

    def get_platform_info(self) -> dict[str, Any]:
        info = {
            "platform": self.platform_name,
            "family": self.family,
            "target_partitions": self._target_partitions,
            "batch_size": self._batch_size,
            "repartition_joins": self._repartition_joins,
            "parquet_pushdown": self._parquet_pushdown,
            "memory_limit": self._memory_limit,
            "temp_dir": self._temp_dir,
            "working_dir": str(self.working_dir),
        }

        if DATAFUSION_DF_AVAILABLE:
            live_version = datafusion.__version__
            info["version"] = live_version
            self.driver_version_actual = live_version

        self._enrich_with_driver_metadata(info)
        self._enrich_with_extension_options(info)
        return info

    def get_tuning_summary(self) -> dict[str, Any]:
        base_summary = super().get_tuning_summary()
        base_summary.update(
            {
                "target_partitions": self._target_partitions,
                "batch_size": self._batch_size,
                "repartition_joins": self._repartition_joins,
                "parquet_pushdown": self._parquet_pushdown,
                "memory_limit": self._memory_limit,
                "temp_dir": self._temp_dir,
                "datafusion_version": datafusion.__version__ if DATAFUSION_DF_AVAILABLE else None,
            }
        )
        return base_summary

    def explain(self, df: DataFusionLazyDF, analyze: bool = False) -> str:
        if analyze:
            return df.explain(analyze=True)
        return df.explain()

    def get_logical_plan(self, df: DataFusionLazyDF) -> str:
        return str(df.logical_plan())

    def get_query_plan(self, df: DataFusionLazyDF) -> dict[str, str]:
        return {
            "logical": self.get_logical_plan(df),
            "physical": self.explain(df),
        }

    def sql(self, query: str) -> DataFusionLazyDF:
        return self.session_ctx.sql(query)

    def register_table(self, name: str, df: DataFusionLazyDF | DataFusionDF) -> None:
        table = df if isinstance(df, pa.Table) else self.collect(df)
        self.session_ctx.register_record_batches(name, [table.to_batches()])

    def register_parquet_table(self, name: str, path: Path) -> None:
        self.session_ctx.register_parquet(name, str(path))

    def to_pandas(self, df: DataFusionLazyDF | DataFusionDF) -> Any:
        if isinstance(df, pa.Table):
            return df.to_pandas()
        table = self.collect(df)
        return table.to_pandas()

    def to_polars(self, df: DataFusionLazyDF | DataFusionDF) -> Any:
        try:
            import polars as pl

            if isinstance(df, pa.Table):
                return pl.from_arrow(df)
            table = self.collect(df)
            return pl.from_arrow(table)
        except ImportError as err:
            raise ImportError("Polars not installed. Install with: pip install polars") from err
