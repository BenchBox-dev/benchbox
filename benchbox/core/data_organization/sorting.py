from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as csv
import pyarrow.parquet as pq
from pyarrow.parquet import ParquetFile

from benchbox.core.data_organization.clustering import HilbertClusterer, ZOrderClusterer
from benchbox.core.data_organization.config import (
    DataOrganizationConfig,
    SortColumn,
    SortOrder,
)
from benchbox.utils.file_format import has_trailing_delimiter
from benchbox.utils.format_converters.base import ArrowTypeMapper, normalize_schema_columns
from benchbox.utils.native_datagen import (
    ORGANIZED_PARQUET_WRITER,
    PARQUET_ROW_GROUP_BYTES,
    PARQUET_WRITER_METADATA_KEY,
)

logger = logging.getLogger(__name__)

_TRAILING_DELIMITER_COLUMN = "__benchbox_trailing_delimiter__"
_DEFAULT_MAX_IN_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
_POSITION_COLUMN = "__benchbox_position__"
_SOURCE_BATCH_ROWS = 16_384
_SOURCE_BATCH_BYTES = 32 * 1024 * 1024
_MAX_OPEN_GROUP_FILES = 64


def _source_has_trailing_delimiter(source_files: list[Path], column_names: list[str]) -> bool:
    if not source_files:
        return False
    return has_trailing_delimiter(source_files[0], "|", column_names)


class SortedParquetWriter:
    def __init__(
        self,
        config: DataOrganizationConfig,
        schema_registry: dict[str, Any] | None = None,
        *,
        lake_rows: dict[Path, int] | None = None,
    ) -> None:
        self.lake_rows = lake_rows
        self.config = config
        self.schema_registry = schema_registry or {}

    def write_sorted_parquet(
        self,
        table_name: str,
        source_files: list[Path],
        output_dir: Path,
    ) -> Path:
        for f in source_files:
            if not f.exists():
                raise FileNotFoundError(f"Source file not found: {f}")

        sort_columns = self.config.get_sort_columns_for_table(table_name)
        partition_columns = self.config.get_partition_columns_for_table(table_name)
        cluster_columns = self.config.get_cluster_columns_for_table(table_name)
        clustering_method = self.config.get_clustering_method_for_table(table_name)

        arrow_table = self._reorder_table(
            self._read_source_files(
                table_name, source_files, bool(sort_columns or partition_columns), bool(cluster_columns)
            ),
            sort_columns,
            partition_columns,
            cluster_columns,
            clustering_method,
        )
        return self._write_table(table_name, arrow_table, output_dir)

    def write_sorted_from_parquet(self, table_name: str, source: Path, output_dir: Path) -> Path:
        with ParquetFile(source) as parquet:
            return self._write_from_parquet(table_name, source, parquet, output_dir)

    def _write_from_parquet(self, table_name: str, source: Path, parquet: pq.ParquetFile, output_dir: Path) -> Path:
        sort_columns = self.config.get_sort_columns_for_table(table_name)
        partition_columns = self.config.get_partition_columns_for_table(table_name)
        cluster_columns = self.config.get_cluster_columns_for_table(table_name)
        clustering_method = self.config.get_clustering_method_for_table(table_name)
        decoder_bytes = self._decoder_workspace(parquet)
        self._check_in_memory_limit(decoder_bytes)
        widths = self._parquet_column_widths(source, parquet)
        if self.config.output_format != "parquet":
            rows = parquet.metadata.num_rows
            self._check_reorder_limit(
                rows,
                rows * sum(widths.values()) + decoder_bytes,
                bool(sort_columns or partition_columns),
                bool(cluster_columns),
            )
            arrow_table = self._reorder_table(
                parquet.read().cast(self._target_schema(table_name, parquet.schema_arrow)),
                sort_columns,
                partition_columns,
                cluster_columns,
                clustering_method,
            )
            return self._write_table(table_name, arrow_table, output_dir)

        output_path = output_dir / f"{table_name}.parquet"
        output_dir.mkdir(parents=True, exist_ok=True)
        rows = self._write_reordered_parquet(
            table_name,
            parquet,
            output_path,
            sort_columns,
            partition_columns,
            cluster_columns,
            clustering_method,
            widths,
            decoder_bytes,
        )
        self._log_written(output_path, rows)
        return output_path

    def _write_table(self, table_name: str, arrow_table: pa.Table, output_dir: Path) -> Path:
        output_path: Path
        if self.config.output_format == "delta":
            output_path = self._write_delta_table(table_name, arrow_table, output_dir)
        elif self.config.output_format == "iceberg":
            output_path = self._write_iceberg_table(table_name, arrow_table, output_dir)
        else:
            output_path = self._write_parquet_table(table_name, arrow_table, output_dir)
        if self.lake_rows is not None and self.config.output_format != "parquet":
            self.lake_rows[output_path] = arrow_table.num_rows
        self._log_written(output_path, arrow_table.num_rows)
        return output_path

    def _log_written(self, output_path: Path, row_count: int) -> None:
        logger.info(
            "Wrote sorted %s output: %s (%s rows, %.1f MB)",
            self.config.output_format,
            output_path.name,
            f"{row_count:,}",
            output_path.stat().st_size / (1024 * 1024),
        )

    def _reorder_table(
        self,
        table: pa.Table,
        sort_columns: list[SortColumn],
        partition_columns: list[str],
        cluster_columns: list[str],
        clustering_method: str,
    ) -> pa.Table:
        if sort_columns or partition_columns:
            table = self._sort_table(table, sort_columns, partition_columns)
        if cluster_columns:
            table = self._cluster_table(table, cluster_columns, clustering_method)
        return table

    def _write_reordered_parquet(
        self,
        table_name: str,
        parquet: pq.ParquetFile,
        output_path: Path,
        sort_columns: list[SortColumn],
        partition_columns: list[str],
        cluster_columns: list[str],
        clustering_method: str,
        widths: dict[str, int],
        decoder_bytes: int,
    ) -> int:
        schema = self._target_schema(table_name, parquet.schema_arrow)
        rows = parquet.metadata.num_rows
        row_bytes = max(1, sum(widths.values()))
        working_row_bytes = row_bytes + 8
        if rows and working_row_bytes > _SOURCE_BATCH_BYTES:
            raise RuntimeError(f"Decoded Parquet row width {working_row_bytes:,} exceeds source batch byte limit")
        retained = rows * (4 if rows < 1 << 32 else 8)
        indexed_row_bytes = 2 * working_row_bytes + 3 * 8
        batch_rows = min(
            _SOURCE_BATCH_ROWS,
            max(1, _SOURCE_BATCH_BYTES // working_row_bytes),
            max(1, (self._memory_limit() - retained - decoder_bytes) // indexed_row_bytes),
        )
        group_rows = self.config.row_group_size
        if rows and self.config.caps_parquet_row_group_bytes:
            group_rows = min(group_rows, max(1, PARQUET_ROW_GROUP_BYTES // row_bytes))
        scatter_bytes = decoder_bytes + indexed_row_bytes * min(rows, batch_rows)
        group_bytes = indexed_row_bytes * min(rows, group_rows)
        self._check_in_memory_limit(retained + max(scatter_bytes, group_bytes))
        destinations = self._destination_positions(
            parquet, sort_columns, partition_columns, cluster_columns, clustering_method, widths
        )
        group_count = -(-rows // group_rows)
        compression = {"snappy": "SNAPPY", "gzip": "GZIP", "zstd": "ZSTD", "none": None}.get(self.config.compression)
        with tempfile.TemporaryDirectory(prefix=f".{output_path.stem}-", dir=output_path.parent) as directory:
            scratch = Path(directory)
            staged = scratch / output_path.name
            with pq.ParquetWriter(
                staged, schema, compression=compression, use_dictionary=True, write_statistics=True
            ) as writer:
                if group_count:
                    scatter_schema = parquet.schema_arrow.append(pa.field(_POSITION_COLUMN, pa.uint64()))
                    self._write_scattered_groups(
                        self._positioned_batches(parquet, destinations, batch_rows),
                        scatter_schema,
                        group_rows,
                        range(group_count),
                        scratch,
                        writer,
                        schema,
                    )
                else:
                    writer.write_table(schema.empty_table())
            staged.replace(output_path)
        return rows

    def _target_schema(self, table_name: str, source: pa.Schema) -> pa.Schema:
        declared = (
            {column["name"]: column for column in normalize_schema_columns(self.schema_registry[table_name])}
            if table_name in self.schema_registry
            else {}
        )
        fields = []
        for field in source:
            column = declared.get(field.name)
            if column is not None:
                field = field.with_nullable(column.get("nullable", True))
                if (
                    self.config.output_format == "parquet"
                    and column["type"].upper() == "TIME"
                    and pa.types.is_string(field.type)
                ):
                    field = field.with_type(pa.time32("ms"))
            fields.append(pa.field(field.name, field.type, nullable=field.nullable))
        return pa.schema(fields, metadata={PARQUET_WRITER_METADATA_KEY: ORGANIZED_PARQUET_WRITER.encode()})

    @staticmethod
    def _cast_group(table: pa.Table, schema: pa.Schema) -> pa.Table:
        for index, field in enumerate(schema):
            if pa.types.is_time(field.type) and pa.types.is_string(table.schema.field(index).type):
                values = table.column(index)
                valid = pc.match_substring_regex(values, r"^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$")
                if pc.any(pc.invert(valid)).as_py():
                    raise ValueError(f"Invalid TIME in {field.name}: expected HH:MM:SS")
                times = pc.strptime(values, format="%H:%M:%S", unit="ms").cast(field.type)
                table = table.set_column(index, field, times)
        return table.cast(schema)

    def _destination_positions(
        self,
        parquet: pq.ParquetFile,
        sort_columns: list[SortColumn],
        partition_columns: list[str],
        cluster_columns: list[str],
        clustering_method: str,
        widths: dict[str, int],
    ) -> np.ndarray:
        key_names = list(dict.fromkeys([*partition_columns, *(sc.name for sc in sort_columns), *cluster_columns]))
        present = parquet.schema_arrow.names
        rows = parquet.metadata.num_rows
        key_bytes = rows * sum(widths[name] for name in key_names if name in widths)
        projected_copies = 1
        workspace_per_row = 16
        if cluster_columns:
            projected_copies = 3 if sort_columns or partition_columns else 2
            workspace_per_row = 48
        workspace_bytes = rows * workspace_per_row
        self._check_in_memory_limit(
            max(
                projected_copies * key_bytes + workspace_bytes,
                key_bytes + self._decoder_workspace(parquet, set(key_names)),
            )
        )
        keys = parquet.read(columns=[name for name in key_names if name in present])
        self._check_in_memory_limit(projected_copies * keys.nbytes + workspace_bytes)
        if not cluster_columns:
            return self._invert(self._sort_order(keys, sort_columns, partition_columns).to_numpy(), rows)
        keyed = keys.append_column(_POSITION_COLUMN, pa.array(np.arange(rows, dtype=np.uint64)))
        keyed = self._reorder_table(keyed, sort_columns, partition_columns, cluster_columns, clustering_method)
        return self._invert(keyed.column(_POSITION_COLUMN).to_numpy(), rows)

    @staticmethod
    def _invert(order: np.ndarray, rows: int) -> np.ndarray:
        destinations = np.empty(rows, dtype=np.uint32 if rows < 1 << 32 else np.uint64)
        destinations[order] = np.arange(rows, dtype=destinations.dtype)
        return destinations

    @staticmethod
    def _decoder_workspace(parquet: pq.ParquetFile, columns: set[str] | None = None) -> int:
        peak = 0
        for index in range(parquet.num_row_groups):
            group = parquet.metadata.row_group(index)
            size = 0
            for i in range(group.num_columns):
                chunk = group.column(i)
                if columns is None or chunk.path_in_schema.split(".", 1)[0] in columns:
                    size += chunk.total_compressed_size + chunk.total_uncompressed_size
            peak = max(peak, size)
        return peak

    @classmethod
    def _nested_width(cls, values: pa.Array) -> int:
        dtype = values.type
        if pa.types.is_struct(dtype):
            return 1 + sum(cls._nested_width(values.field(i)) for i in range(dtype.num_fields))
        if pa.types.is_list(dtype) or pa.types.is_large_list(dtype) or pa.types.is_fixed_size_list(dtype):
            length = (
                dtype.list_size if pa.types.is_fixed_size_list(dtype) else pc.max(pc.list_value_length(values)).as_py()
            )
            return 9 + (length or 0) * cls._nested_width(values.values)
        if pa.types.is_dictionary(dtype):
            return cls._nested_width(values.dictionary)
        if (
            pa.types.is_string(dtype)
            or pa.types.is_binary(dtype)
            or pa.types.is_large_string(dtype)
            or pa.types.is_large_binary(dtype)
        ):
            return 9 + (pc.max(pc.binary_length(values)).as_py() or 0)
        return cls._fixed_parquet_width(dtype)

    @classmethod
    def _measure_nested_width(cls, source: Path, parquet: pq.ParquetFile, name: str) -> int:
        leaves = [
            parquet.schema.column(i)
            for i in range(len(parquet.schema))
            if parquet.schema.column(i).path.startswith(f"{name}.")
        ]
        dictionaries = [leaf.path for leaf in leaves if leaf.physical_type == "BYTE_ARRAY"]
        maximum = 0
        with ParquetFile(source, read_dictionary=dictionaries) as reader:
            for index in range(parquet.num_row_groups):
                group = parquet.metadata.row_group(index)
                required = 0
                for i in range(group.num_columns):
                    column = group.column(i)
                    if not column.path_in_schema.startswith(f"{name}."):
                        continue
                    leaf = parquet.schema.column(i)
                    per_value = 24 + max(leaf.length, 16) + 10 * leaf.max_definition_level
                    required += column.total_compressed_size + 2 * column.total_uncompressed_size
                    required += per_value * column.num_values
                    if "DELTA_BYTE_ARRAY" in column.encodings:
                        required += column.num_values * column.total_uncompressed_size
                cls._check_in_memory_limit(required)
                for batch in reader.iter_batches(row_groups=[index], columns=[name]):
                    maximum = max(maximum, cls._nested_width(batch.column(0)))
        return maximum

    @classmethod
    def _parquet_column_widths(cls, source: Path, parquet: pq.ParquetFile) -> dict[str, int]:
        widths = {}
        variable = {}
        variable_lists = {}
        for field in parquet.schema_arrow:
            dtype = field.type
            if pa.types.is_dictionary(dtype):
                dtype = dtype.value_type
            if pa.types.is_string(dtype) or pa.types.is_binary(dtype):
                variable[field.name] = 5
            elif pa.types.is_large_string(dtype) or pa.types.is_large_binary(dtype):
                variable[field.name] = 9
            elif pa.types.is_struct(dtype) or (
                (pa.types.is_fixed_size_list(dtype) or pa.types.is_list(dtype) or pa.types.is_large_list(dtype))
                and (
                    pa.types.is_nested(dtype.value_type)
                    or pa.types.is_binary(dtype.value_type)
                    or pa.types.is_string(dtype.value_type)
                    or pa.types.is_large_binary(dtype.value_type)
                    or pa.types.is_large_string(dtype.value_type)
                )
            ):
                widths[field.name] = cls._measure_nested_width(source, parquet, field.name)
            elif pa.types.is_fixed_size_list(dtype):
                value_width = cls._fixed_parquet_width(dtype.value_type) - 1
                widths[field.name] = 1 + dtype.list_size * value_width + (dtype.list_size + 7) // 8
            elif pa.types.is_list(dtype) or pa.types.is_large_list(dtype):
                variable_lists[field.name] = cls._fixed_parquet_width(dtype.value_type)
            else:
                widths[field.name] = cls._fixed_parquet_width(dtype)
        if variable:
            widths.update(cls._measure_binary_widths(source, parquet, variable))
        for name, element_width in variable_lists.items():
            dtype = parquet.schema_arrow.field(name).type
            offset_bytes = 8 if pa.types.is_large_list(dtype) else 4
            offset_and_validity = offset_bytes + 1
            max_elements = 0
            for index in range(parquet.metadata.num_row_groups):
                group = parquet.metadata.row_group(index)
                leaves = [
                    column
                    for column_index in range(group.num_columns)
                    if (column := group.column(column_index)).path_in_schema.startswith(f"{name}.")
                ]
                if len(leaves) != 1:
                    raise RuntimeError(f"Cannot bound decoded Parquet list column {name}")
                cls._check_in_memory_limit(
                    leaves[0].num_values * element_width + 2 * offset_and_validity * group.num_rows + offset_bytes
                )
                max_elements = max(max_elements, cls._max_list_length(parquet, index, name))
            widths[name] = 9 + max_elements * element_width
        return widths

    @staticmethod
    def _max_list_length(parquet: pq.ParquetFile, index: int, name: str) -> int:
        return pc.max(pc.list_value_length(parquet.read_row_group(index, columns=[name])[name])).as_py() or 0

    @staticmethod
    def _fixed_parquet_width(dtype: pa.DataType) -> int:
        if pa.types.is_boolean(dtype) or pa.types.is_null(dtype):
            return 2
        try:
            return 1 + dtype.byte_width
        except (TypeError, ValueError):
            raise RuntimeError(f"Cannot bound decoded Parquet column of type {dtype}") from None

    @classmethod
    def _measure_binary_widths(cls, source: Path, parquet: pq.ParquetFile, offsets: dict[str, int]) -> dict[str, int]:
        maxima = dict.fromkeys(offsets, 0)
        names = list(offsets)
        with ParquetFile(source, read_dictionary=names) as reader:
            for index in range(parquet.metadata.num_row_groups):
                group = parquet.metadata.row_group(index)
                projected = []
                required = 0
                for i in range(group.num_columns):
                    column = group.column(i)
                    name = column.path_in_schema
                    if name not in offsets:
                        continue
                    if "DELTA_BYTE_ARRAY" in column.encodings:
                        maxima[name] = max(maxima[name], cls._prefix_width(parquet, index, column))
                    else:
                        projected.append(name)
                        required += column.total_uncompressed_size + (5 + 2 * offsets[name]) * column.num_values
                        required += offsets[name] - 1
                if projected:
                    cls._check_in_memory_limit(required)
                    cls._update_binary_maxima(reader.read_row_group(index, columns=projected), maxima)
        return {name: maxima[name] + offset for name, offset in offsets.items()}

    @classmethod
    def _prefix_width(cls, parquet: pq.ParquetFile, index: int, column: pq.ColumnChunkMetaData) -> int:
        max_value = column.total_uncompressed_size + 17
        cls._check_in_memory_limit(2 * max_value)
        batch_size = min(65_536, cls._memory_limit() // (2 * max_value))
        maximum = 0
        for batch in parquet.iter_batches(batch_size=batch_size, row_groups=[index], columns=[column.path_in_schema]):
            maximum = max(maximum, pc.max(pc.binary_length(batch.column(0))).as_py() or 0)
        return maximum

    @staticmethod
    def _update_binary_maxima(projected: pa.Table, maxima: dict[str, int]) -> None:
        for name in projected.column_names:
            column = projected[name]
            if not pa.types.is_dictionary(column.type):
                raise RuntimeError(f"Cannot bound dictionary decode for Parquet column {name}")
            for chunk in column.chunks:
                max_width = pc.max(pc.binary_length(chunk.dictionary)).as_py() or 0
                maxima[name] = max(maxima[name], max_width)

    @staticmethod
    def _positioned_batches(
        parquet: pq.ParquetFile, destinations: np.ndarray, batch_rows: int
    ) -> Iterator[pa.RecordBatch]:
        offset = 0
        for batch in parquet.iter_batches(batch_size=batch_rows):
            end = offset + batch.num_rows
            yield batch.append_column(_POSITION_COLUMN, pa.array(destinations[offset:end], type=pa.uint64()))
            offset = end

    def _write_scattered_groups(
        self,
        batches: Iterable[pa.RecordBatch],
        scatter_schema: pa.Schema,
        group_rows: int,
        groups: range,
        scratch: Path,
        writer: pq.ParquetWriter,
        output_schema: pa.Schema,
    ) -> None:
        groups_per_shard = -(-len(groups) // _MAX_OPEN_GROUP_FILES)
        shards = range(groups.start, groups.stop, groups_per_shard)
        paths = {start: scratch / f"{start}-{groups_per_shard}.arrow" for start in shards}
        with ExitStack() as stack:
            writers = {}
            for start, path in paths.items():
                sink = stack.enter_context(pa.OSFile(str(path), "wb"))
                writers[start] = stack.enter_context(pa.ipc.new_stream(sink, scatter_schema))
            for batch in batches:
                buckets = batch.column(batch.num_columns - 1).to_numpy() // group_rows
                buckets -= groups.start
                buckets //= groups_per_shard
                order = np.argsort(buckets, kind="stable")
                sorted_batch = batch.take(pa.array(order))
                start = 0
                for bucket, shard in enumerate(shards, start=1):
                    stop = int(buckets.searchsorted(np.uint64(bucket), sorter=order))
                    if stop > start:
                        writers[shard].write_batch(sorted_batch.slice(start, stop - start))
                        start = stop
                del batch, buckets, order, sorted_batch
        for start, path in paths.items():
            if groups_per_shard == 1:
                writer.write_table(self._cast_group(self._read_group(path), output_schema), row_group_size=group_rows)
            else:
                with pa.OSFile(str(path), "rb") as source, pa.ipc.open_stream(source) as stream:
                    self._write_scattered_groups(
                        stream,
                        scatter_schema,
                        group_rows,
                        range(start, min(start + groups_per_shard, groups.stop)),
                        scratch,
                        writer,
                        output_schema,
                    )
                path.unlink()

    @staticmethod
    def _read_group(path: Path) -> pa.Table:
        with pa.OSFile(str(path), "rb") as source:
            table = pa.ipc.open_stream(source).read_all()
        path.unlink()
        ordered = table.take(pc.sort_indices(table, sort_keys=[(_POSITION_COLUMN, "ascending")]))
        return ordered.drop([_POSITION_COLUMN])

    def _read_source_files(self, table_name: str, source_files: list[Path], sorts: bool, clusters: bool) -> pa.Table:
        column_names = self._get_column_names(table_name)
        columns = self.schema_registry.get(table_name, {}).get("columns", [])
        column_types = {
            col["name"]: ArrowTypeMapper.map_sql_type_to_arrow(col["type"], strict=True)
            for col in columns
            if "type" in col
        }
        self._check_tbl_decode_limit(source_files, column_names, column_types, sorts, clusters)
        table = self._read_tbl_files(source_files, column_names, column_types)
        if not any("nullable" in column for column in columns):
            return table
        fields = [
            field.with_nullable(column.get("nullable", field.nullable))
            for field, column in zip(table.schema, columns, strict=True)
        ]
        return table.cast(pa.schema(fields))

    @classmethod
    def _check_tbl_decode_limit(
        cls,
        source_files: list[Path],
        column_names: list[str] | None,
        column_types: dict[str, pa.DataType],
        sorts: bool,
        clusters: bool,
    ) -> None:
        row_overhead = 0
        if column_names is not None:
            row_overhead = 5 + sum(cls._csv_field_overhead(column_types.get(name)) for name in column_names)

        block_size = min(1 << 20, max(1, cls._memory_limit() // 2))
        text_bytes = rows = separators = 0
        for path in source_files:
            previous = b""
            with pa.input_stream(path) as stream:
                while block := stream.read(block_size):
                    text_bytes += len(block)
                    rows += block.count(b"\n") + block.count(b"\r") - block.count(b"\r\n")
                    if previous == b"\r" and block.startswith(b"\n"):
                        rows -= 1
                    previous = block[-1:]
                    if column_names is None:
                        separators += block.count(b"|")
                    cls._check_tbl_working_set(text_bytes, rows, separators, row_overhead, sorts, clusters)
                    del block
            if previous and previous not in (b"\n", b"\r"):
                rows += 1
            cls._check_tbl_working_set(text_bytes, rows, separators, row_overhead, sorts, clusters)

    @classmethod
    def _csv_field_overhead(cls, dtype: pa.DataType | None) -> int:
        if dtype is None or pa.types.is_large_binary(dtype) or pa.types.is_large_string(dtype):
            return 9
        if pa.types.is_binary(dtype) or pa.types.is_string(dtype):
            return 5
        return cls._fixed_parquet_width(dtype)

    @classmethod
    def _check_tbl_working_set(
        cls, text_bytes: int, rows: int, separators: int, row_overhead: int, sorts: bool, clusters: bool
    ) -> None:
        decoded_bytes = text_bytes + (rows * row_overhead if row_overhead else (rows + separators) * 9)
        cls._check_in_memory_limit(text_bytes + decoded_bytes)
        cls._check_reorder_limit(rows, decoded_bytes, sorts, clusters)

    @classmethod
    def _check_reorder_limit(cls, rows: int, decoded_bytes: int, sorts: bool, clusters: bool) -> None:
        copies = 2 if sorts or clusters else 1
        workspace_per_row = 24 if clusters else 16 if sorts else 0
        cls._check_in_memory_limit(copies * decoded_bytes + rows * workspace_per_row)

    @staticmethod
    def _memory_limit() -> int:
        raw_limit = os.getenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES")
        limit = _DEFAULT_MAX_IN_MEMORY_BYTES
        if raw_limit is not None:
            try:
                parsed = int(raw_limit)
                if parsed > 0:
                    limit = parsed
            except ValueError:
                logger.warning("Ignoring invalid BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES=%r", raw_limit)

        return limit

    @classmethod
    def _check_in_memory_limit(cls, total_size: int) -> None:
        limit = cls._memory_limit()
        if total_size > limit:
            raise RuntimeError(
                "Data organization currently uses in-memory reordering; "
                f"input size {total_size:,} bytes exceeds safety limit {limit:,} bytes. "
                "Reduce scale factor or increase BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES."
            )

    @staticmethod
    def _rows_for_byte_target(rows: int, size: int) -> int:
        return max(1, PARQUET_ROW_GROUP_BYTES * rows // size)

    def _write_parquet_table(self, table_name: str, arrow_table: pa.Table, output_dir: Path) -> Path:
        output_path = output_dir / f"{table_name}.parquet"
        output_dir.mkdir(parents=True, exist_ok=True)

        compression_map = {
            "snappy": "SNAPPY",
            "gzip": "GZIP",
            "zstd": "ZSTD",
            "none": None,
        }
        compression = compression_map.get(self.config.compression)

        arrow_table = arrow_table.replace_schema_metadata(
            {**(arrow_table.schema.metadata or {}), PARQUET_WRITER_METADATA_KEY: ORGANIZED_PARQUET_WRITER.encode()}
        )
        row_group_size = self.config.row_group_size
        if self.config.caps_parquet_row_group_bytes and arrow_table.nbytes:
            row_group_size = min(row_group_size, self._rows_for_byte_target(arrow_table.num_rows, arrow_table.nbytes))
        pq.write_table(
            arrow_table,
            output_path,
            compression=compression,
            use_dictionary=True,
            write_statistics=True,
            row_group_size=row_group_size,
        )
        return output_path

    def _write_delta_table(self, table_name: str, arrow_table: pa.Table, output_dir: Path) -> Path:
        try:
            from deltalake import write_deltalake
            from deltalake.writer import WriterProperties
        except ImportError as exc:
            raise RuntimeError(
                "Delta output requires the 'deltalake' package. Install with: uv add deltalake --optional table-formats"
            ) from exc

        output_path = output_dir / table_name
        output_path.mkdir(parents=True, exist_ok=True)

        compression_map = {
            "snappy": "SNAPPY",
            "gzip": "GZIP",
            "zstd": "ZSTD",
            "none": "UNCOMPRESSED",
        }
        writer_properties = WriterProperties(compression=compression_map.get(self.config.compression, "SNAPPY"))
        write_deltalake(
            str(output_path),
            arrow_table,
            mode="overwrite",
            writer_properties=writer_properties,
            name=table_name,
            description=f"BenchBox sorted data for {table_name}",
        )
        return output_path

    def _write_iceberg_table(self, table_name: str, arrow_table: pa.Table, output_dir: Path) -> Path:
        try:
            from benchbox.utils.format_converters import IcebergConverter
        except ImportError as exc:
            raise RuntimeError(
                "Iceberg output requires conversion support dependencies (pyiceberg). "
                "Install with: uv add pyiceberg --optional table-formats"
            ) from exc

        return IcebergConverter().write_arrow_table(arrow_table, table_name, output_dir, self.config.compression)

    def _get_column_names(self, table_name: str) -> list[str] | None:
        schema = self.schema_registry.get(table_name)
        if schema and "columns" in schema:
            return [col["name"] for col in schema["columns"]]
        return None

    def _read_tbl_files(
        self,
        source_files: list[Path],
        column_names: list[str] | None,
        column_types: dict[str, pa.DataType] | None = None,
    ) -> pa.Table:
        read_column_names = column_names
        if column_names is not None and _source_has_trailing_delimiter(source_files, column_names):
            read_column_names = [*column_names, _TRAILING_DELIMITER_COLUMN]

        read_options = csv.ReadOptions(
            autogenerate_column_names=read_column_names is None,
            column_names=read_column_names,
        )
        parse_options = csv.ParseOptions(delimiter="|")
        convert_options = csv.ConvertOptions(column_types=column_types, null_values=[""], strings_can_be_null=True)

        tables = []
        for source_file in source_files:
            table = csv.read_csv(
                source_file, read_options=read_options, parse_options=parse_options, convert_options=convert_options
            )
            tables.append(table)

        combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]

        last_col = combined.column_names[-1]
        if last_col == _TRAILING_DELIMITER_COLUMN or column_names is None:
            last_values = combined.column(last_col)
            if last_values.null_count == len(last_values) or (
                pa.types.is_string(last_values.type) and pc.all(pc.equal(last_values, "")).as_py()
            ):
                combined = combined.drop(last_col)

        return combined

    def _sort_table(
        self,
        table: pa.Table,
        sort_columns: list[SortColumn],
        partition_columns: list[str] | None = None,
    ) -> pa.Table:
        return table.take(self._sort_order(table, sort_columns, partition_columns))

    def _sort_order(
        self,
        table: pa.Table,
        sort_columns: list[SortColumn],
        partition_columns: list[str] | None = None,
    ) -> pa.Array:
        available = set(table.column_names)
        partition_columns = partition_columns or []
        for partition_col in partition_columns:
            if partition_col not in available:
                raise ValueError(
                    f"Partition column '{partition_col}' not found in table. Available columns: {sorted(available)}"
                )
        for sc in sort_columns:
            if sc.name not in available:
                raise ValueError(f"Sort column '{sc.name}' not found in table. Available columns: {sorted(available)}")

        sort_keys: list[tuple[str, str]] = [(partition_col, "ascending") for partition_col in partition_columns]
        seen = set(partition_columns)
        for sc in sort_columns:
            if sc.name in seen:
                continue
            sort_keys.append((sc.name, "ascending" if sc.order == SortOrder.ASC else "descending"))
            seen.add(sc.name)

        return pc.sort_indices(table, sort_keys=sort_keys)

    def _cluster_table(self, table: pa.Table, cluster_columns: list[str], clustering_method: str) -> pa.Table:
        if clustering_method == "z_order":
            return ZOrderClusterer().cluster_table(table, cluster_columns)
        if clustering_method == "hilbert":
            return HilbertClusterer().cluster_table(table, cluster_columns)
        raise ValueError(f"Unsupported clustering method: {clustering_method}")
