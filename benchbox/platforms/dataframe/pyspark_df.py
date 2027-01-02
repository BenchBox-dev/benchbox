# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from benchbox.platforms.pyspark import (
    PYSPARK_AVAILABLE,
    PYSPARK_VERSION,
    SparkSessionManager,
)

if PYSPARK_AVAILABLE:
    from pyspark.sql import DataFrame, SparkSession, functions as spark_functions
    from pyspark.sql.column import Column
    from pyspark.sql.types import StringType, StructField, StructType
    from pyspark.sql.window import Window

    F = spark_functions
else:
    DataFrame = Any
    SparkSession = Any
    Column = Any
    F = None
    Window = Any
    StringType = Any
    StructField = Any
    StructType = Any

from benchbox.core.dataframe.tuning import DataFrameTuningConfiguration
from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.core.spark_local import failed_task_attempts, failed_task_total, local_master
from benchbox.platforms.base.spark_execution_mixin import spark_pandas_to_arrow
from benchbox.platforms.dataframe.expression_family import (
    ExpressionFamilyAdapter,
)
from benchbox.platforms.dataframe.shared_loading import (
    decimal_arrow_types,
    decimal_text_pattern,
    resolve_empty_string_restore_columns,
)
from benchbox.utils.file_format import TRAILING_DUMMY_COLUMN, has_trailing_delimiter

if TYPE_CHECKING:
    import pyarrow as pa
    from pyspark.sql.window import WindowSpec

logger = logging.getLogger(__name__)

if PYSPARK_AVAILABLE:
    PySparkDF = DataFrame
    PySparkLazyDF = DataFrame
    PySparkExpr = Column
else:
    PySparkDF = Any
    PySparkLazyDF = Any
    PySparkExpr = Any


def _with_aligned_decimals(table: Any) -> Any:
    import pyarrow as pa

    for index, field in enumerate(table.schema):
        if not pa.types.is_decimal(field.type):
            continue
        column = table.column(index)
        buffers = (chunk.buffers()[1] for chunk in column.chunks)
        if any(buffer is not None and buffer.address % field.type.byte_width for buffer in buffers):
            table = table.set_column(index, field, column.take(pa.array(range(len(column)), pa.int64())))
    return table


def _arrow_batches_to_table(df: Any) -> Any:
    import pyarrow as pa
    from pyspark.sql.pandas.types import to_arrow_schema

    batches = df._collect_as_arrow()
    return pa.Table.from_batches(batches, schema=batches[0].schema if batches else to_arrow_schema(df.schema))


def _spark_path(path: Path) -> str:
    return re.sub(r"([*?\[\]{}])", r"\\\1", str(path))


class PySparkDataFrameAdapter(ExpressionFamilyAdapter[PySparkDF, PySparkLazyDF, PySparkExpr]):
    def __init__(
        self,
        working_dir: str | Path | None = None,
        verbose: bool = False,
        very_verbose: bool = False,
        tuning_config: DataFrameTuningConfiguration | None = None,
        master: str | None = None,
        app_name: str = "BenchBox-TPC-H",
        driver_memory: str = "4g",
        executor_memory: str | None = None,
        shuffle_partitions: int | None = None,
        enable_aqe: bool = True,
        allow_third_party_extensions: bool = False,
        **spark_config: Any,
    ) -> None:
        if not PYSPARK_AVAILABLE:
            raise ImportError(
                'PySpark not installed. Install with: pip install "benchbox[pyspark]"  (or: uv add benchbox --extra pyspark)'
            )

        super().__init__(
            working_dir=working_dir,
            verbose=verbose,
            very_verbose=very_verbose,
            tuning_config=tuning_config,
        )

        self._user_master = master
        self._master = master or local_master()
        self._app_name = app_name
        self._driver_memory = driver_memory
        self._executor_memory = executor_memory
        self._shuffle_partitions = shuffle_partitions or os.cpu_count() or 8
        self._enable_aqe = enable_aqe
        self.allow_third_party_extensions = bool(allow_third_party_extensions)
        self._spark_config = spark_config

        self._spark: SparkSession | None = None
        self._session_claimed = False
        self._staged: tempfile.TemporaryDirectory[str] | None = None

        self._validate_and_apply_tuning()

    def _apply_tuning(self) -> None:
        config = self._tuning_config

        if config.parallelism.thread_count is not None:
            self._master = self._user_master or local_master(config.parallelism.thread_count)
            self._shuffle_partitions = config.parallelism.thread_count
            self._log_verbose(f"Set master={self._master}, shuffle_partitions={self._shuffle_partitions}")

        if config.memory.memory_limit is not None:
            self._driver_memory = config.memory.memory_limit
            self._log_verbose(f"Set driver_memory={self._driver_memory}")

        if config.execution.streaming_mode:
            self._log_verbose("Note: streaming_mode not applicable to PySpark batch DataFrames")

    @property
    def platform_name(self) -> str:
        return "PySpark"

    @property
    def engine_in_process_tree(self) -> bool:
        return self._master.startswith("local")

    def tpcdi_hooks(self) -> Any:
        if type(self) is not PySparkDataFrameAdapter:
            return None
        from benchbox.core.tpcdi.hooks import DataFrameTPCDIHooks

        return DataFrameTPCDIHooks("pyspark")

    def _get_or_create_session(self) -> SparkSession:
        if self._spark is None:
            self._spark = SparkSessionManager.get_or_create(
                master=self._master,
                app_name=self._app_name,
                driver_memory=self._driver_memory,
                executor_memory=self._executor_memory,
                shuffle_partitions=self._shuffle_partitions,
                enable_aqe=self._enable_aqe,
                extra_configs=self._spark_config,
                verbose=self.verbose,
            )
            self._session_claimed = True
            self.begin_task_attempt_count()

            if self.verbose and self._spark is not None:
                master = self._spark.sparkContext.master
                self._log_verbose(f"SparkSession acquired: master={master}")

        return self._spark

    @property
    def spark(self) -> SparkSession:
        return self._get_or_create_session()

    def begin_task_attempt_count(self) -> None:
        if self._spark is not None and getattr(self, "_master", "").startswith("local"):
            self._failed_task_baseline = failed_task_total(self._spark)

    def failed_task_attempts(self) -> int | str | None:
        if self._spark is None or not getattr(self, "_master", "").startswith("local"):
            return None
        return failed_task_attempts(self._spark, self._failed_task_baseline)

    def _discard_staged(self) -> None:
        if self._staged is not None:
            self._staged.cleanup()
            self._staged = None

    def _staging_root(self) -> Path | None:
        return None

    def close(self) -> None:
        self._discard_staged()
        if self._session_claimed:
            SparkSessionManager.release()
            self._session_claimed = False
            if self.verbose:
                self._log_verbose("SparkSession reference released")
        self._spark = None

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def __enter__(self) -> PySparkDataFrameAdapter:
        return self

    def __exit__(self, exc_type: type | None, exc_val: BaseException | None, exc_tb: Any) -> None:
        self.close()

    def _ensure_spark(self) -> None:
        _ = self.spark

    def col(self, name: str) -> PySparkExpr:
        self._ensure_spark()
        return F.col(name)

    def lit(self, value: Any) -> PySparkExpr:
        self._ensure_spark()
        return F.lit(value)

    def date_sub(self, column: PySparkExpr, days: int) -> PySparkExpr:
        self._ensure_spark()
        return F.date_sub(column, days)

    def date_add(self, column: PySparkExpr, days: int) -> PySparkExpr:
        self._ensure_spark()
        return F.date_add(column, days)

    def cast_date(self, column: PySparkExpr) -> PySparkExpr:
        return column.cast("date")

    def cast_string(self, column: PySparkExpr) -> PySparkExpr:
        return column.cast("string")

    def sum(self, column: str) -> PySparkExpr:
        self._ensure_spark()
        return F.sum(F.col(column))

    def mean(self, column: str) -> PySparkExpr:
        self._ensure_spark()
        return F.avg(F.col(column))

    def count(self, column: str | None = None) -> PySparkExpr:
        self._ensure_spark()
        if column:
            return F.count(F.col(column))
        return F.count(F.lit(1))

    def min(self, column: str) -> PySparkExpr:
        self._ensure_spark()
        return F.min(F.col(column))

    def max(self, column: str) -> PySparkExpr:
        self._ensure_spark()
        return F.max(F.col(column))

    def when(self, condition: PySparkExpr) -> Any:
        self._ensure_spark()
        return F.when(condition, True)

    def concat_str(self, *columns: str, separator: str = "") -> PySparkExpr:
        self._ensure_spark()
        if separator:
            return F.concat_ws(separator, *[F.col(c) for c in columns])
        return F.concat(*[F.col(c) for c in columns])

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
    ) -> PySparkLazyDF:
        path_str = _spark_path(path)

        reader = self.spark.read.option("delimiter", delimiter).option("header", str(has_header).lower())

        if null_marker is not None and column_names and has_trailing_delimiter(path, delimiter, column_names):
            extended_names = column_names + [TRAILING_DUMMY_COLUMN]
            schema = self._build_schema(extended_names)
            df = reader.schema(schema).csv(path_str)
            df = df.drop(TRAILING_DUMMY_COLUMN)
        elif column_names:
            schema = self._build_schema(column_names)
            df = reader.schema(schema).csv(path_str)
        else:
            df = reader.option("inferSchema", "true").csv(path_str)

        present = resolve_empty_string_restore_columns(string_columns, null_marker, df.columns)
        if present:
            df = df.fillna("", subset=present)

        decimal_columns = decimal_arrow_types(column_types or {})
        if not decimal_columns:
            return df
        df = df.withColumns({name: F.when(F.col(name) != (null_marker or ""), F.col(name)) for name in decimal_columns})
        return df if amounts_as_text else self._type_amounts(df, decimal_columns, checked=True)

    def _type_amounts(
        self, df: PySparkLazyDF, decimal_columns: Mapping[str, pa.DataType], *, checked: bool
    ) -> PySparkLazyDF:
        amounts = {}
        for name, kind in decimal_columns.items():
            declared = f"decimal({kind.precision},{kind.scale})"
            text = F.col(name)
            amount = text.cast(declared)
            if checked:
                refused = text.isNotNull() & (~text.rlike(decimal_text_pattern(kind.scale)) | amount.isNull())
                problem = F.raise_error(F.concat(F.lit(f"column {name} is not a {declared}: "), text))
                amount = F.when(refused, problem).otherwise(amount)
            amounts[name] = amount
        return df.withColumns(amounts)

    def _build_schema(self, column_names: list[str]) -> StructType:
        return StructType([StructField(name, StringType(), nullable=True) for name in column_names])

    def read_parquet(self, path: Path) -> PySparkLazyDF:
        return self.spark.read.parquet(_spark_path(path))

    def collect(self, df: PySparkLazyDF) -> pa.Table:
        if hasattr(df, "toArrow"):
            return df.toArrow()
        if hasattr(df, "_collect_as_arrow"):
            return _arrow_batches_to_table(df)
        return spark_pandas_to_arrow(df)

    def get_row_count(self, df: PySparkLazyDF | pa.Table) -> int:
        return df.count() if hasattr(df, "count") else df.num_rows

    def _count_loaded_text_rows(self, df: PySparkLazyDF, decimal_columns: Mapping[str, pa.DataType]) -> int:
        checked = self._type_amounts(df, decimal_columns, checked=True)
        counts = checked.agg(F.count("*"), *(F.count(checked[name]) for name in decimal_columns))
        return counts.collect()[0][0]

    def scalar(self, df: PySparkDF, column: str | None = None) -> Any:
        rows = df.limit(2).collect()

        if len(rows) == 0:
            raise ValueError("Cannot extract scalar from empty DataFrame")
        if len(rows) > 1:
            raise ValueError("Expected exactly one row, got multiple")

        first_row = rows[0]

        if column is not None:
            return first_row[column]

        return first_row[0]

    def scalar_to_df(self, data: dict[str, Any]) -> PySparkDF:
        self._ensure_spark()
        from pyspark.sql import Row

        row = Row(**data)
        return self._spark.createDataFrame([row])

    def _build_window_spec(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> WindowSpec:
        self._ensure_spark()
        window = Window.partitionBy(*[F.col(c) for c in partition_by]) if partition_by else Window.partitionBy()

        order_cols = []
        for col_name, ascending in order_by:
            col_expr = F.col(col_name)
            if ascending:
                order_cols.append(col_expr.asc())
            else:
                order_cols.append(col_expr.desc())

        if order_cols:
            window = window.orderBy(*order_cols)

        return window

    def _build_aggregate_window_spec(
        self,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> WindowSpec:
        self._ensure_spark()
        window = Window.partitionBy(*[F.col(c) for c in partition_by]) if partition_by else Window.partitionBy()

        if order_by:
            order_cols = []
            for col_name, ascending in order_by:
                col_expr = F.col(col_name)
                order_cols.append(col_expr.asc() if ascending else col_expr.desc())
            window = window.orderBy(*order_cols)
            window = window.rowsBetween(Window.unboundedPreceding, Window.currentRow)

        return window

    def _over_ordered_window(
        self,
        window_fn: Callable[[], PySparkExpr],
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        return window_fn().over(self._build_window_spec(order_by, partition_by))

    def _offset_window(
        self,
        offset_fn: Callable[..., PySparkExpr],
        column: str,
        offset: int,
        order_by: list[tuple[str, bool]] | None,
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_window_spec(order_by or [(column, True)], partition_by)
        return offset_fn(F.col(column), offset).over(window_spec)

    @staticmethod
    def _ordered_window(order_by: Sequence[OrderKey], partition_by: Sequence[str]) -> WindowSpec:
        order = []
        for key in order_by:
            direction = "desc" if key.descending else "asc"
            null_order = "last" if key.nulls_last else "first"
            order.append(getattr(F.col(key.column), f"{direction}_nulls_{null_order}")())
        return Window.partitionBy(*partition_by).orderBy(*order)

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PySparkExpr:
        return F.row_number().over(self._ordered_window(order_by, partition_by))

    def ordered_lead(self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PySparkExpr:
        return F.lead(F.col(column), 1).over(self._ordered_window(order_by, partition_by))

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> PySparkExpr:
        window = self._ordered_window(order_by, partition_by).rowsBetween(Window.unboundedPreceding, Window.currentRow)
        return F.last(F.col(column), ignorenulls=True).over(window)

    def with_calendar_window(
        self,
        df: PySparkLazyDF,
        *,
        partition_by: Sequence[str],
        order_by: str,
        months: int,
        aggregates: Mapping[str, CalendarAggregate],
    ) -> PySparkLazyDF:
        if not aggregates:
            return df

        keys = [*partition_by, order_by]
        key_names = [f"key_{index}" for index in range(len(keys))]
        date_name = key_names[-1]
        value_names = [f"value_{index}" for index in range(len(aggregates))]
        key_columns = [F.col(name).alias(key) for name, key in zip(keys, key_names, strict=True)]
        dates = df.select(*key_columns).distinct().alias("dates")
        history = df.select(
            *key_columns,
            *[
                F.col(aggregate.column).alias(value)
                for aggregate, value in zip(aggregates.values(), value_names, strict=True)
            ],
        ).alias("history")
        current_date = F.col(f"dates.{date_name}")
        history_date = F.col(f"history.{date_name}")
        within_window = (history_date > F.add_months(current_date, -months)) & (history_date <= current_date)
        for key in key_names[:-1]:
            within_window = within_window & F.col(f"dates.{key}").eqNullSafe(F.col(f"history.{key}"))

        summaries = (
            dates.join(history, within_window, "left")
            .groupBy(*(F.col(f"dates.{key}") for key in key_names))
            .agg(
                *[
                    getattr(F, aggregate.kind)(F.col(f"history.{value}")).alias(value)
                    for aggregate, value in zip(aggregates.values(), value_names, strict=True)
                ]
            )
            .alias("summaries")
        )
        original = df.alias("original")
        matches = F.lit(True)
        for name, key in zip(keys, key_names, strict=True):
            matches = matches & F.col(f"original.`{name.replace('`', '``')}`").eqNullSafe(F.col(f"summaries.{key}"))

        return original.join(summaries, matches, "left").select(
            *[F.col(f"original.`{name.replace('`', '``')}`") for name in df.columns if name not in aggregates],
            *(F.col(f"summaries.{value}").alias(name) for name, value in zip(aggregates, value_names, strict=True)),
        )

    def _uses_native_time(self) -> bool:
        from pyspark.sql import types

        return hasattr(types, "TimeType") and self.spark.conf.get("spark.sql.timeType.enabled", "false") == "true"

    def cast_arrow_type(self, column: PySparkExpr, arrow_type: Any) -> PySparkExpr:
        import pyarrow as pa
        from pyspark.sql.pandas.types import from_arrow_type

        if pa.types.is_time(arrow_type) and not self._uses_native_time():
            return column.cast(StringType())
        return column.cast(from_arrow_type(arrow_type, prefer_timestamp_ntz=True))

    def parse_text(self, column: PySparkExpr, arrow_type: Any) -> PySparkExpr:
        return self.cast_arrow_type(column, arrow_type)

    def arrow_to_native(self, table: Any) -> PySparkLazyDF:
        import pyarrow as pa

        time_fields = [(index, field) for index, field in enumerate(table.schema) if pa.types.is_time(field.type)]
        if time_fields and not self._uses_native_time():
            import pyarrow.compute as pc

            for index, field in time_fields:
                text = pc.cast(table.column(index), pa.string())
                text = pc.replace_substring_regex(text, r"\.0+$", "")
                table = table.set_column(index, field.with_type(pa.string()), text)

        from pyspark.sql.pandas.types import from_arrow_type

        schema = StructType(
            [
                StructField(field.name, from_arrow_type(field.type, prefer_timestamp_ntz=True), field.nullable)
                for field in table.schema
            ]
        )
        if self._runs_in_local_mode():
            return self._read_from_disk(table, schema)
        rows = table.to_pylist() if (PYSPARK_VERSION or "").startswith("3.") else table
        return self.spark.createDataFrame(rows, schema=schema)

    def _runs_in_local_mode(self) -> bool:
        return self._master.startswith("local")

    def _read_from_disk(self, table: Any, schema: StructType) -> PySparkLazyDF:
        import pyarrow.parquet as pq

        if self._staged is None:
            self._staged = tempfile.TemporaryDirectory(prefix="benchbox-arrow-", dir=self._staging_root())
        path = Path(self._staged.name) / f"{uuid4().hex}.parquet"
        pq.write_table(table, path)
        return self.spark.read.schema(schema).parquet(str(path))

    def native_to_arrow(self, df: PySparkLazyDF) -> Any:
        if hasattr(df, "toArrow"):
            return _with_aligned_decimals(df.toArrow())
        return _with_aligned_decimals(_arrow_batches_to_table(df))

    def window_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        return self._over_ordered_window(F.rank, order_by, partition_by)

    def window_row_number(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        return self._over_ordered_window(F.row_number, order_by, partition_by)

    def window_dense_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        return self._over_ordered_window(F.dense_rank, order_by, partition_by)

    def window_sum(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_aggregate_window_spec(partition_by, order_by)
        return F.sum(F.col(column)).over(window_spec)

    def window_avg(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_aggregate_window_spec(partition_by, order_by)
        return F.avg(F.col(column)).over(window_spec)

    def window_count(
        self,
        column: str | None = None,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_aggregate_window_spec(partition_by, order_by)
        if column:
            return F.count(F.col(column)).over(window_spec)
        else:
            return F.count(F.lit(1)).over(window_spec)

    def window_min(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_aggregate_window_spec(partition_by, None)
        return F.min(F.col(column)).over(window_spec)

    def window_max(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_aggregate_window_spec(partition_by, None)
        return F.max(F.col(column)).over(window_spec)

    def window_lag(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PySparkExpr:
        return self._offset_window(F.lag, column, offset, order_by, partition_by)

    def window_lead(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PySparkExpr:
        return self._offset_window(F.lead, column, offset, order_by, partition_by)

    def window_ntile(
        self,
        n: int,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        window_spec = self._build_window_spec(order_by, partition_by)
        return F.ntile(n).over(window_spec)

    def window_percent_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        return self._over_ordered_window(F.percent_rank, order_by, partition_by)

    def window_cume_dist(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PySparkExpr:
        return self._over_ordered_window(F.cume_dist, order_by, partition_by)

    def rename_columns(self, df: PySparkLazyDF, mapping: dict[str, str]) -> PySparkLazyDF:
        result = df
        for old_name, new_name in mapping.items():
            if old_name in df.columns:
                result = result.withColumnRenamed(old_name, new_name)
        return result

    def _concat_dataframes(self, dfs: list[PySparkLazyDF]) -> PySparkLazyDF:
        if len(dfs) == 1:
            return dfs[0]
        return self.union_all(*dfs)

    def _get_first_row(self, df: pa.Table) -> tuple | None:
        if df.num_rows == 0:
            return None
        return tuple(column[0].as_py() for column in df.columns)

    def get_platform_info(self) -> dict[str, Any]:
        info = {
            "platform": self.platform_name,
            "family": self.family,
            "master": self._master,
            "driver_memory": self._driver_memory,
            "shuffle_partitions": self._shuffle_partitions,
            "aqe_enabled": self._enable_aqe,
            "working_dir": str(self.working_dir),
        }

        if PYSPARK_AVAILABLE:
            info["version"] = PYSPARK_VERSION

        self._enrich_with_extension_options(info)
        return info

    def get_tuning_summary(self) -> dict[str, Any]:
        base_summary = super().get_tuning_summary()
        base_summary.update(
            {
                "master": self._master,
                "driver_memory": self._driver_memory,
                "executor_memory": self._executor_memory,
                "shuffle_partitions": self._shuffle_partitions,
                "aqe_enabled": self._enable_aqe,
                "spark_version": PYSPARK_VERSION,
            }
        )
        return base_summary

    def explain(self, df: PySparkLazyDF, mode: str = "extended") -> str:
        old_stdout = sys.stdout
        sys.stdout = buffer = io.StringIO()
        try:
            df.explain(mode=mode)
        finally:
            sys.stdout = old_stdout

        return buffer.getvalue()

    def get_query_plan(self, df: PySparkLazyDF) -> dict[str, str]:
        return {
            "logical": self.explain(df, "simple"),
            "physical": self.explain(df, "extended"),
        }

    def sql(self, query: str) -> PySparkLazyDF:
        return self.spark.sql(query)

    def register_table(self, name: str, df: PySparkLazyDF) -> None:
        df.createOrReplaceTempView(name)

    def to_pandas(self, df: PySparkLazyDF) -> Any:
        return df.toPandas()

    def to_polars(self, df: PySparkLazyDF) -> Any:
        try:
            import polars as pl
        except ImportError as e:
            raise ImportError("Polars not installed. Install with: pip install polars") from e

        try:
            if hasattr(df, "toArrow"):
                arrow_table = df.toArrow()
                return pl.from_arrow(arrow_table)
        except Exception:
            pass

        pandas_df = df.toPandas()
        return pl.from_pandas(pandas_df)
