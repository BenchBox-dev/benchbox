# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pyarrow as pa

try:
    import polars as pl

    POLARS_AVAILABLE = True
except ImportError:
    pl = None
    POLARS_AVAILABLE = False

from benchbox.core.dataframe.tuning import DataFrameTuningConfiguration
from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.core.execution_engine import (
    ExecutionEngineReceipt,
    ExecutionEngineUnavailableError,
    ObservationNotRecognizedError,
)
from benchbox.core.platform_manifest import DEFAULT_EXECUTION_ENGINE
from benchbox.core.removed_options import reject_removed_keywords
from benchbox.platforms.dataframe.expression_family import (
    ExpressionFamilyAdapter,
)
from benchbox.platforms.dataframe.shared_loading import (
    decimal_arrow_types,
    decimal_text_pattern,
    dialect_preserves_empty_strings,
)
from benchbox.platforms.polars_compat import (
    ENGINE_AFFINITY_KEY,
    active_runtime,
    collect_accepts_engine,
    collect_affinity,
    collect_engine_supported,
    csv_empty_string_option,
    default_collect_engine,
    reader_rechunk_effective,
    reader_rechunk_option,
    scan_hive_parquet,
)
from benchbox.utils.file_format import (
    TRAILING_DUMMY_COLUMN,
    get_column_names_with_trailing,
    has_trailing_delimiter,
    is_tpc_format,
)
from benchbox.utils.polars_collection import collect_engine_option, collect_frame

logger = logging.getLogger(__name__)

if POLARS_AVAILABLE:
    PolarsDF = pl.DataFrame
    PolarsLazyDF = pl.LazyFrame
    PolarsExpr = pl.Expr
else:
    PolarsDF = Any
    PolarsLazyDF = Any
    PolarsExpr = Any


_DECIMAL_DIGITS = 38
_DIGITS_FOR_LARGE_SUMS = 12


def exact_product_type(precision: int, scale: int) -> Any:
    whole_digits = precision - scale + _DIGITS_FOR_LARGE_SUMS
    return pl.Decimal(_DECIMAL_DIGITS, max(scale, min(3 * scale, _DECIMAL_DIGITS - whole_digits)))


def widen_decimals(frame: PolarsLazyDF) -> PolarsLazyDF:
    types = {
        name: exact_product_type(dtype.precision, dtype.scale)
        for name, dtype in frame.collect_schema().items()
        if isinstance(dtype, pl.Decimal)
    }
    return frame.cast(types) if types else frame


_STREAMING_PLAN_MARK = "streaming engine node"
_IN_MEMORY_PLAN_HEADER = re.compile(r"\s*(?:di)?graph\s+polars_query\s*\{")
_FALLBACK_LEGEND = re.compile(r'COLOR="([^"]+)">\u2b24</FONT> in-memory engine fallback')


def classify_physical_plan(graph: str) -> str | None:
    if _STREAMING_PLAN_MARK in graph:
        legend = _FALLBACK_LEGEND.search(graph)
        if legend is None:
            return None
        return "mixed" if f'fillcolor="{legend.group(1)}"' in graph else "streaming"
    if _IN_MEMORY_PLAN_HEADER.match(graph):
        return "in-memory"
    return None


def physical_plan_unavailable_reason() -> str | None:
    parameters = inspect.signature(pl.LazyFrame.show_graph).parameters
    missing = [name for name in ("engine", "plan_stage") if name not in parameters]
    if missing:
        return (
            f"the installed Polars LazyFrame.show_graph has no {' or '.join(missing)} parameter, "
            "so no physical plan can be read"
        )
    return None


def _series_to_date(series: PolarsDF) -> PolarsDF:
    if series.dtype == pl.String:
        return series.str.to_date()
    return series.cast(pl.Date)


def polars_cast_date(column: PolarsExpr) -> PolarsExpr:
    return column.map_batches(_series_to_date, return_dtype=pl.Date, is_elementwise=True)


class PolarsDataFrameAdapter(ExpressionFamilyAdapter[PolarsDF, PolarsLazyDF, PolarsExpr]):
    supports_dataframe_throughput = True

    def tpch_refresh_backend(self) -> Any:
        from benchbox.platforms.dataframe.tpch_refresh_backends import PolarsRefreshBackend

        return PolarsRefreshBackend(self)

    def __init__(
        self,
        working_dir: str | Path | None = None,
        verbose: bool = False,
        very_verbose: bool = False,
        rechunk: bool = True,
        n_rows: int | None = None,
        tuning_config: DataFrameTuningConfiguration | None = None,
        execution_engine: str = "default",
        allow_third_party_extensions: bool = False,
        **removed: Any,
    ) -> None:
        reject_removed_keywords("polars", removed)
        if removed:
            raise TypeError(f"PolarsDataFrameAdapter got unexpected keyword arguments: {sorted(removed)}")
        if not POLARS_AVAILABLE:
            raise ImportError("Polars not installed. Install with: pip install polars")

        super().__init__(
            working_dir=working_dir,
            verbose=verbose,
            very_verbose=very_verbose,
            tuning_config=tuning_config,
        )

        self.rechunk = rechunk
        self.n_rows = n_rows
        self.allow_third_party_extensions = bool(allow_third_party_extensions)
        self.engine = execution_engine

        pl.enable_string_cache()

        self._engine_receipt = self.resolve_execution_engine(execution_engine)

        self._validate_and_apply_tuning()

    def _tuning_engine(self) -> str | None:
        from benchbox.core.execution_engine import resolve_requested

        affinity = self._tuning_config.execution.engine_affinity
        if affinity is not None:
            resolved = resolve_requested("polars", affinity)
            if self._tuning_config.execution.streaming_mode and resolved != "streaming":
                raise ValueError(
                    f"Conflicting tuning execution engines: engine_affinity={affinity!r} and streaming_mode=True"
                )
            return resolved
        if self._tuning_config.execution.streaming_mode:
            return "streaming"
        return None

    def resolve_execution_engine(self, requested: str) -> ExecutionEngineReceipt:
        from benchbox.core.execution_engine import (
            ExecutionEngineResolution,
            resolve_requested,
            supported_execution_engines,
        )

        resolved = resolve_requested("polars", requested)
        explicit = None if resolved == DEFAULT_EXECUTION_ENGINE else resolved
        tuning = self._tuning_engine()
        ordered: tuple[tuple[str, str | None, ExecutionEngineResolution], ...] = (
            ("explicit setting", explicit, "explicit"),
            ("tuning file", tuning, "tuning_profile"),
        )
        present = [(source, value, resolution) for source, value, resolution in ordered if value is not None]
        if len({value for _, value, _ in present}) > 1:
            raise ValueError(
                "Conflicting execution engine sources: "
                + " vs ".join(f"{source} requests {value!r}" for source, value, _ in present)
            )
        affinity = collect_affinity()
        if tuning is not None:
            logger.warning(
                "Tuning [%s]: tuning file selects execution engine %r; runs with different engines may not be comparable",
                self.platform_name,
                tuning,
            )
        if affinity is not None:
            logger.warning(
                "Tuning [%s]: %s is set; runs with different engines may not be comparable",
                self.platform_name,
                ENGINE_AFFINITY_KEY,
            )
        selected: str
        resolution: ExecutionEngineResolution
        if present:
            _, selected, resolution = present[0]
            if selected != DEFAULT_EXECUTION_ENGINE and not collect_engine_supported(selected):
                raise ExecutionEngineUnavailableError(
                    f"Polars {pl.__version__} does not support execution engine {selected!r}"
                )
        else:
            selected, resolution = default_collect_engine(), "version_default"
        engines = supported_execution_engines("polars")
        collect_kwargs = collect_engine_option(selected) if present and collect_accepts_engine() else {}
        applied_native: dict[str, Any] = {"collect_kwargs": collect_kwargs}
        applied_native[ENGINE_AFFINITY_KEY] = affinity
        return ExecutionEngineReceipt(
            requested=selected if present else resolved,
            applied=selected,
            applied_class=engines[selected].engine_class if selected in engines else None,
            applied_native=applied_native,
            resolution=resolution,
        )

    def _apply_tuning(self) -> None:
        import os

        config = self._tuning_config

        if config.parallelism.thread_count is not None:
            os.environ["POLARS_MAX_THREADS"] = str(config.parallelism.thread_count)
            self._log_verbose(f"Set POLARS_MAX_THREADS={config.parallelism.thread_count}")
            self._record_runtime_tuning(f"POLARS_MAX_THREADS={config.parallelism.thread_count}")

        if not config.memory.rechunk_after_filter:
            self.rechunk = False
            self._log_verbose("Disabled rechunk from tuning configuration")
            self._record_runtime_tuning("rechunk_after_filter=off")

        if config.memory.chunk_size is not None:
            pl.Config.set_streaming_chunk_size(config.memory.chunk_size)
            self._log_verbose(f"Set streaming chunk size={config.memory.chunk_size}")
            self._record_runtime_tuning(f"streaming_chunk_size={config.memory.chunk_size}")

    @property
    def platform_name(self) -> str:
        return "Polars"

    def tpcdi_hooks(self) -> Any:
        from benchbox.core.tpcdi.hooks import DataFrameTPCDIHooks

        return DataFrameTPCDIHooks("polars")

    @property
    def collect_engine(self) -> str:
        return self._engine_receipt.applied_native["collect_kwargs"].get("engine", DEFAULT_EXECUTION_ENGINE)

    OBSERVED_ENGINE_SOURCE = "explain"

    def engine_observation_gap(self) -> str | None:
        return physical_plan_unavailable_reason()

    def observe_execution_engine(self, lazy: Any) -> str | None:
        engine = self.collect_engine
        graph = lazy.show_graph(
            engine="auto" if engine == DEFAULT_EXECUTION_ENGINE else engine,
            raw_output=True,
            plan_stage="physical",
        )
        observed = classify_physical_plan(str(graph))
        if observed is None:
            raise ObservationNotRecognizedError("physical plan format not recognized")
        return observed

    def materialize(self, df: PolarsLazyDF) -> PolarsDF:
        return collect_frame(df, self.collect_engine)

    def col(self, name: str) -> PolarsExpr:
        return pl.col(name)

    def lit(self, value: Any) -> PolarsExpr:
        return pl.lit(value)

    def element(self) -> PolarsExpr:
        return pl.element()

    def date_sub(self, column: PolarsExpr, days: int) -> PolarsExpr:

        return column - pl.duration(days=days)

    def date_add(self, column: PolarsExpr, days: int) -> PolarsExpr:
        return column + pl.duration(days=days)

    def cast_date(self, column: PolarsExpr) -> PolarsExpr:
        return polars_cast_date(column)

    def cast_string(self, column: PolarsExpr) -> PolarsExpr:
        return column.cast(pl.Utf8)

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
    ) -> PolarsLazyDF:
        decimal_columns = decimal_arrow_types(column_types or {})
        scan_kwargs: dict[str, Any] = {
            "separator": delimiter,
            "has_header": has_header,
            **reader_rechunk_option("scan_csv", self.rechunk),
            "ignore_errors": True,
            "truncate_ragged_lines": True,
            **csv_empty_string_option(dialect_preserves_empty_strings(null_marker)),
        }

        if self.n_rows is not None:
            scan_kwargs["n_rows"] = self.n_rows

        overrides: dict[str, Any] = dict.fromkeys([*decimal_columns, *(string_columns or [])], pl.String)
        trailing = (
            bool(column_names)
            and (is_tpc_format(path) or delimiter == "|")
            and has_trailing_delimiter(path, delimiter, column_names)
        )
        if trailing:
            column_names = get_column_names_with_trailing(column_names, trailing)
            overrides[TRAILING_DUMMY_COLUMN] = pl.String
            scan_kwargs["truncate_ragged_lines"] = False
        if column_names:
            scan_kwargs["new_columns"] = column_names
        for name, normalized_type in (temporal_columns or {}).items():
            overrides[name] = pl.Date if normalized_type == "date32" else pl.Datetime("us")
        if overrides:
            scan_kwargs["schema_overrides"] = overrides

        frame = pl.scan_csv(path, glob=False, **scan_kwargs)
        if trailing and len(frame.collect_schema()) > len(column_names):
            raise ValueError(f"Text file has more fields than the declared columns: {path}")
        if decimal_columns:
            missing = dict.fromkeys(("", null_marker or ""))
            frame = frame.with_columns(pl.col(name).replace(missing) for name in decimal_columns)
        if trailing and not amounts_as_text:
            self._count_loaded_text_rows(frame, decimal_columns)
            frame = frame.drop(TRAILING_DUMMY_COLUMN)
        if amounts_as_text or not decimal_columns:
            return frame
        return self._type_amounts(frame, decimal_columns, checked=True)

    def _deferred_check_options(self, decimal_columns: Mapping[str, pa.DataType]) -> dict[str, Any]:
        return {"amounts_as_text": True}

    def _has_unchecked_columns(self, df: PolarsLazyDF) -> bool:
        return TRAILING_DUMMY_COLUMN in df.collect_schema()

    def _type_amounts(
        self, df: PolarsLazyDF, decimal_columns: Mapping[str, pa.DataType], *, checked: bool
    ) -> PolarsLazyDF:
        amounts = []
        for name, kind in decimal_columns.items():
            value = pl.col(name)
            if checked:
                refused = pl.lit("invalid decimal: ") + value
                value = pl.when(~value.str.contains(decimal_text_pattern(kind.scale))).then(refused).otherwise(value)
            amounts.append(value.cast(pl.Decimal(kind.precision, kind.scale)).alias(name))
        if not checked:
            df = df.drop(TRAILING_DUMMY_COLUMN, strict=False)
        return widen_decimals(df.with_columns(amounts))

    def read_parquet(self, path: Path) -> PolarsLazyDF:
        scan_kwargs: dict[str, Any] = reader_rechunk_option("scan_parquet", self.rechunk)

        if self.n_rows is not None:
            scan_kwargs["n_rows"] = self.n_rows

        lf = pl.scan_parquet(path, glob=False, hive_partitioning=False, **scan_kwargs)

        schema = lf.collect_schema()
        cat_cols = [name for name, dtype in schema.items() if dtype == pl.Categorical]
        if cat_cols:
            lf = lf.with_columns([pl.col(c).cast(pl.String) for c in cat_cols])

        return widen_decimals(lf)

    def _load_hive_parquet_files(self, file_paths: list[Path], column_types: dict[str, str]) -> PolarsLazyDF:
        frame = scan_hive_parquet(file_paths, column_types, rechunk=self.rechunk, n_rows=self.n_rows)
        if frame is None:
            raise ValueError(f"No declared types for the partition columns of {file_paths[0]}")
        return widen_decimals(frame)

    def collect(self, df: PolarsLazyDF) -> PolarsDF:
        if isinstance(df, pl.LazyFrame):
            return self.materialize(df)
        return df

    def get_row_count(self, df: PolarsDF | PolarsLazyDF) -> int:
        if isinstance(df, pl.LazyFrame):
            return self.materialize(df.select(pl.len())).item()
        return len(df)

    def _count_loaded_text_rows(self, df: PolarsLazyDF, decimal_columns: Mapping[str, pa.DataType]) -> int:
        amount_counts = (pl.col(name).count().alias(f"amount_count_{i}") for i, name in enumerate(decimal_columns))
        counts = [pl.len(), *amount_counts]
        trailing = self._has_unchecked_columns(df)
        if trailing:
            extra_values = pl.col(TRAILING_DUMMY_COLUMN).ne("").sum().alias("extra_values")
            counts += [extra_values, pl.all().count().name.prefix("column_count_")]
        result = self.materialize(self._type_amounts(df, decimal_columns, checked=True).select(counts))
        if trailing and result["extra_values"].item():
            raise ValueError("Text file has values in a column beyond the declared columns")
        return result.item(0, 0)

    def scalar(self, df: PolarsDF | PolarsLazyDF, column: str | None = None) -> Any:
        if isinstance(df, pl.LazyFrame):
            df = self.materialize(df)

        if len(df) == 0:
            raise ValueError("Cannot extract scalar from empty DataFrame")

        if column is not None:
            return df.select(column).item()

        if len(df.columns) == 1:
            return df.item()

        return df.select(df.columns[0]).item()

    def scalar_to_df(self, data: dict[str, Any]) -> PolarsDF:
        return pl.DataFrame({k: [v] for k, v in data.items()})

    def _concat_dataframes(self, dfs: list[PolarsLazyDF]) -> PolarsLazyDF:
        if len(dfs) == 1:
            return dfs[0]
        return pl.concat(dfs, how="vertical_relaxed")

    def _get_first_row(self, df: PolarsDF) -> tuple | None:
        if isinstance(df, pl.LazyFrame):
            df = self.materialize(df)

        if len(df) == 0:
            return None

        return tuple(df.row(0))

    effective_config_fields = frozenset({"thread_limit"})

    def effective_config_values(self) -> dict[str, Any]:
        return {"thread_limit": pl.thread_pool_size()}

    def get_platform_info(self) -> dict[str, Any]:
        from dataclasses import asdict

        receipt = asdict(self._engine_receipt)
        receipt["applied_native"] = dict(receipt.get("applied_native") or {})
        info = {
            "platform": self.platform_name,
            "family": self.family,
            "execution_engine": receipt,
            "rechunk": self.rechunk,
            "rechunk_effective": reader_rechunk_effective(self.rechunk),
            "working_dir": str(self.working_dir),
        }

        if POLARS_AVAILABLE:
            info["version"] = pl.__version__
            info["polars_runtime_package"], info["polars_runtime_version"] = active_runtime()

        self._enrich_with_extension_options(info)
        return info

    def when(self, condition: PolarsExpr) -> Any:
        return pl.when(condition)

    def concat_str(self, *columns: str, separator: str = "") -> PolarsExpr:
        return pl.concat_str([pl.col(c) for c in columns], separator=separator)

    def sum(self, column: str) -> PolarsExpr:
        return pl.col(column).sum()

    def mean(self, column: str) -> PolarsExpr:
        return pl.col(column).mean()

    def count(self) -> PolarsExpr:
        return pl.len()

    def min(self, column: str) -> PolarsExpr:
        return pl.col(column).min()

    def max(self, column: str) -> PolarsExpr:
        return pl.col(column).max()

    def _polars_window_rank(
        self,
        method: str,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        order_col, ascending = order_by[0]
        expr = pl.col(order_col)

        if ascending:
            rank_expr = expr.rank(method=method)
        else:
            rank_expr = expr.rank(method=method, descending=True)

        if partition_by:
            return rank_expr.over(partition_by)
        return rank_expr

    def window_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        return self._polars_window_rank("min", order_by, partition_by)

    def window_row_number(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        return self._polars_window_rank("ordinal", order_by, partition_by)

    def window_dense_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        return self._polars_window_rank("dense", order_by, partition_by)

    def window_sum(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PolarsExpr:
        if order_by:
            sum_expr = pl.col(column).cum_sum()
        else:
            sum_expr = pl.col(column).sum()

        if partition_by:
            return sum_expr.over(partition_by)
        return sum_expr

    def window_avg(
        self,
        column: str,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PolarsExpr:
        if order_by:
            avg_expr = pl.col(column).cum_sum() / pl.col(column).cum_count()
        else:
            avg_expr = pl.col(column).mean()

        if partition_by:
            return avg_expr.over(partition_by)
        return avg_expr

    def window_count(
        self,
        column: str | None = None,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PolarsExpr:
        if order_by:
            if column:
                count_expr = pl.col(column).cum_count()
            else:
                count_expr = pl.lit(1).cum_sum()
        else:
            if column:
                count_expr = pl.col(column).count()
            else:
                count_expr = pl.len()

        if partition_by:
            return count_expr.over(partition_by)
        return count_expr

    def window_min(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        min_expr = pl.col(column).min()

        if partition_by:
            return min_expr.over(partition_by)
        return min_expr

    def window_max(
        self,
        column: str,
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        max_expr = pl.col(column).max()

        if partition_by:
            return max_expr.over(partition_by)
        return max_expr

    @staticmethod
    def _window_order_columns(order_by: list[tuple[str, bool]] | None, column: str) -> tuple[list[str], bool]:
        order_by = order_by or [(column, True)]
        directions = {ascending for _, ascending in order_by}
        if len(directions) > 1:
            raise ValueError(
                "Polars window helpers require a uniform ORDER BY direction, "
                f"got {order_by!r}; encode mixed directions per column first."
            )
        return [name for name, _ in order_by], order_by[0][1]

    def window_lag(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PolarsExpr:
        order_cols, ascending = self._window_order_columns(order_by, column)
        parts = partition_by if partition_by else [pl.lit(1)]
        return pl.col(column).shift(offset).over(parts, order_by=order_cols, descending=not ascending)

    def window_lead(
        self,
        column: str,
        offset: int = 1,
        partition_by: list[str] | None = None,
        order_by: list[tuple[str, bool]] | None = None,
    ) -> PolarsExpr:
        order_cols, ascending = self._window_order_columns(order_by, column)
        parts = partition_by if partition_by else [pl.lit(1)]
        return pl.col(column).shift(-offset).over(parts, order_by=order_cols, descending=not ascending)

    def window_ntile(
        self,
        n: int,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        order_cols, ascending = self._window_order_columns(order_by, order_by[0][0])
        rank_col: PolarsExpr = pl.struct(order_cols) if len(order_cols) > 1 else pl.col(order_cols[0])
        r0 = rank_col.rank(method="ordinal", descending=not ascending) - pl.lit(1)
        count_expr = pl.col(order_cols[0]).count()
        base = count_expr // n
        rem = count_expr % n
        big = rem * (base + pl.lit(1))
        denom = pl.when(base == pl.lit(0)).then(pl.lit(1)).otherwise(base)
        ntile_expr = (
            pl.when(r0 < big)
            .then(r0 // (base + pl.lit(1)) + pl.lit(1))
            .otherwise(rem + (r0 - big) // denom + pl.lit(1))
            .cast(pl.Int64)
        )
        if partition_by:
            return ntile_expr.over(partition_by)
        return ntile_expr

    def window_percent_rank(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        order_col, ascending = order_by[0]
        rank_expr = pl.col(order_col).rank(method="min", descending=not ascending)
        count_expr = pl.col(order_col).count()
        pct_expr = (rank_expr.cast(pl.Float64) - pl.lit(1.0)) / (count_expr.cast(pl.Float64) - pl.lit(1.0))
        if partition_by:
            return pct_expr.over(partition_by)
        return pct_expr

    def window_cume_dist(
        self,
        order_by: list[tuple[str, bool]],
        partition_by: list[str] | None = None,
    ) -> PolarsExpr:
        order_col, ascending = order_by[0]
        rank_expr = pl.col(order_col).rank(method="max", descending=not ascending)
        count_expr = pl.col(order_col).count()
        cd_expr = rank_expr.cast(pl.Float64) / count_expr.cast(pl.Float64)
        if partition_by:
            return cd_expr.over(partition_by)
        return cd_expr

    @staticmethod
    def _ordered_permutation(order_by: Sequence[OrderKey]) -> tuple[list[PolarsExpr], dict[str, list[bool]]]:
        keys = [pl.col(key.column) for key in order_by]
        directions = {
            "descending": [key.descending for key in order_by],
            "nulls_last": [key.nulls_last for key in order_by],
            "maintain_order": True,
        }
        return keys, directions

    def _in_order(
        self,
        value: PolarsExpr,
        order_by: Sequence[OrderKey],
        partition_by: Sequence[str],
        transform: Any,
    ) -> PolarsExpr:
        keys, options = self._ordered_permutation(order_by)
        inverse = pl.arg_sort_by(keys, **options).arg_sort()
        ordered = transform(value.sort_by(keys, **options)).gather(inverse)
        return ordered.over(list(partition_by)) if partition_by else ordered

    def ordered_row_number(self, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PolarsExpr:
        keys, options = self._ordered_permutation(order_by)
        position = pl.arg_sort_by(keys, **options).arg_sort() + 1
        return position.over(list(partition_by)) if partition_by else position

    def ordered_lead(self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()) -> PolarsExpr:
        return self._in_order(pl.col(column), order_by, partition_by, lambda ordered: ordered.shift(-1))

    def ordered_last_non_null(
        self, column: str, order_by: Sequence[OrderKey], partition_by: Sequence[str] = ()
    ) -> PolarsExpr:
        return self._in_order(pl.col(column), order_by, partition_by, lambda ordered: ordered.forward_fill())

    def with_calendar_window(
        self,
        df: PolarsLazyDF,
        *,
        partition_by: Sequence[str],
        order_by: str,
        months: int,
        aggregates: Mapping[str, CalendarAggregate],
    ) -> PolarsLazyDF:
        period = f"{months}mo"
        windows = [
            getattr(pl.col(aggregate.column), aggregate.kind)()
            .rolling(order_by, period=period, closed="right")
            .over(list(partition_by))
            .alias(name)
            for name, aggregate in aggregates.items()
        ]
        return df.sort([*partition_by, order_by], maintain_order=True).with_columns(windows)

    def cast_arrow_type(self, column: PolarsExpr, arrow_type: Any) -> PolarsExpr:
        import pyarrow as pa

        return column.cast(pl.from_arrow(pa.array([], type=arrow_type)).dtype)

    def parse_text(self, column: PolarsExpr, arrow_type: Any) -> PolarsExpr:
        import pyarrow as pa

        if pa.types.is_date(arrow_type):
            return column.str.to_date("%Y-%m-%d")
        if pa.types.is_timestamp(arrow_type):
            return column.str.to_datetime(time_unit=arrow_type.unit)
        if pa.types.is_time(arrow_type):
            return column.str.to_time("%H:%M:%S")
        if pa.types.is_boolean(arrow_type):
            return column.replace_strict({"true": True, "false": False}, return_dtype=pl.Boolean)
        return self.cast_arrow_type(column, arrow_type)

    def arrow_to_native(self, table: Any) -> PolarsLazyDF:
        return pl.from_arrow(table).lazy()

    def native_to_arrow(self, df: PolarsLazyDF) -> Any:
        return self.materialize(df).to_arrow()

    def union_all(self, *dataframes: PolarsLazyDF) -> PolarsLazyDF:
        if len(dataframes) == 0:
            raise ValueError("At least one DataFrame required for union")
        if len(dataframes) == 1:
            return dataframes[0]
        return pl.concat(list(dataframes), how="vertical_relaxed")

    def rename_columns(self, df: PolarsLazyDF, mapping: dict[str, str]) -> PolarsLazyDF:
        return df.rename(mapping)
