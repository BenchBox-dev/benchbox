from __future__ import annotations

import contextlib
import ctypes
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Callable

import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq

from benchbox.utils.datagen_version import PARQUET_WRITER, PARTITIONED_PARQUET_WRITER
from benchbox.utils.format_converters.base import (
    BaseFormatConverter,
    ConversionError,
    ConversionOptions,
    ConversionResult,
    SchemaError,
    normalize_schema_columns,
)
from benchbox.utils.native_datagen import PARQUET_WRITER_METADATA_KEY
from benchbox.utils.parquet_ownership import file_checksum, ownership_path, published_checksums, record_ownership

_PARTITION_RECEIPT = "_benchbox_parquet_checksums.json"


def _verify_partition_ownership(
    dataset: Path,
    destination: Path,
    checksums: Mapping[str, str] | None,
    *,
    require_receipt: bool = False,
) -> None:
    error = f"Cannot replace unowned partitioned Parquet destination: {destination}"
    if dataset.is_symlink() or not dataset.is_dir():
        raise ConversionError(error)

    receipt = dataset / _PARTITION_RECEIPT
    has_receipt = receipt.is_file() and not receipt.is_symlink()
    if require_receipt and (not has_receipt or checksums is None):
        raise ConversionError(error)
    if has_receipt:
        if receipt.stat().st_nlink > 1:
            raise ConversionError(error)
        try:
            recorded = json.loads(receipt.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ConversionError(error) from exc
        if not isinstance(recorded, dict) or (checksums is not None and recorded != checksums):
            raise ConversionError(error)
        checksums = recorded

    if checksums is None or (not checksums and not has_receipt):
        raise ConversionError(error)

    files: dict[str, Path] = {}
    directories: set[Path] = set()
    for path in dataset.rglob("*"):
        if path.is_symlink():
            raise ConversionError(error)
        if path.is_dir():
            directories.add(path.relative_to(dataset))
        elif path != receipt or not has_receipt:
            if not path.is_file() or path.suffix != ".parquet" or path.stat().st_nlink > 1:
                raise ConversionError(error)
            files[path.relative_to(dataset).as_posix()] = path

    parents = {parent for name in files for parent in Path(name).parents if parent != Path(".")}
    if files.keys() != checksums.keys() or directories != parents:
        raise ConversionError(error)
    if any(file_checksum(path) != checksums[name] for name, path in files.items()):
        raise ConversionError(error)


def _rename_path(source: Path, target: Path) -> None:
    if os.name == "nt":
        source.rename(target)
        return
    if source.is_file() and not source.is_symlink():
        os.link(source, target)
        with contextlib.suppress(OSError):
            source.unlink()
        return
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(library, "renamex_np"):
        result = library.renamex_np(os.fsencode(source), os.fsencode(target), 0x4)
    elif sys.platform.startswith("linux") and hasattr(library, "renameat2"):
        result = library.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    else:
        raise OSError("Atomic no-replace publication is unsupported on this platform")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def _withdraw_installed(destination: Path, original: os.stat_result) -> None:
    recovery = Path(tempfile.mkdtemp(prefix=f".{destination.name}.recovery-", dir=destination.parent))
    candidate = recovery / "installed"
    try:
        destination.rename(candidate)
        if not os.path.samestat(candidate.lstat(), original):
            _rename_path(candidate, destination)
            raise FileExistsError(destination)
        if candidate.is_dir():
            shutil.rmtree(candidate)
        else:
            candidate.unlink()
    except OSError as exc:
        if candidate.exists() or candidate.is_symlink():
            raise OSError(f"Rollback candidate retained at {candidate}: {exc}") from exc
        raise
    finally:
        with contextlib.suppress(OSError):
            recovery.rmdir()


@contextlib.contextmanager
def publish_staged_output(
    staged: Path | None,
    destination: Path,
    *,
    partitioned: bool,
    expected: os.stat_result | None,
    checksums: Mapping[str, str] | None,
    manifest: Path | None = None,
    new_checksums: Mapping[str, str] | None = None,
) -> Iterator[None]:
    original = staged.stat() if staged is not None else None
    backup = None
    if expected is not None:
        root = Path(tempfile.mkdtemp(prefix=f".{destination.name}.backup-", dir=destination.parent))
        backup = root / "previous"
        try:
            destination.rename(backup)
        except BaseException:
            root.rmdir()
            raise
    installed = False
    receipt = None
    try:
        if backup is not None and expected is not None:
            if not os.path.samestat(expected, backup.lstat()):
                raise ConversionError(f"Parquet destination changed during conversion: {destination}")
            if partitioned:
                _verify_partition_ownership(backup, destination, checksums)
            elif not backup.is_file() or backup.is_symlink() or backup.stat().st_nlink > 1:
                raise ConversionError(f"Cannot replace unowned Parquet destination: {destination}")
            elif checksums is not None and checksums != {".": file_checksum(backup)}:
                raise ConversionError(f"Parquet destination changed during conversion: {destination}")
        if staged is not None and original is not None:
            if manifest is not None and new_checksums is not None:
                receipt = record_ownership(destination, original, manifest, new_checksums)
            _rename_path(staged, destination)
            installed = True
        yield
    except BaseException:
        try:
            if receipt is not None:
                with contextlib.suppress(OSError):
                    receipt.unlink(missing_ok=True)
            if installed and original is not None:
                _withdraw_installed(destination, original)
            if backup is not None:
                if destination.exists() or destination.is_symlink():
                    raise FileExistsError(destination)
                _rename_path(backup, destination)
                backup.parent.rmdir()
        except OSError as exc:
            recovery = f"; previous dataset remains at {backup}" if backup is not None else ""
            raise ConversionError(f"Could not restore {destination}: {exc}{recovery}") from exc
        raise
    if backup is not None and expected is not None:
        shutil.rmtree(backup.parent, ignore_errors=True)
        if manifest is not None and published_checksums(destination, expected, manifest) is not None:
            with contextlib.suppress(OSError):
                ownership_path(destination, expected).unlink()


def _publish_partitioned(staged: Path, destination: Path, checksums: Mapping[str, str] | None) -> None:
    expected = destination.lstat() if destination.exists() or destination.is_symlink() else None
    with publish_staged_output(staged, destination, partitioned=True, expected=expected, checksums=checksums):
        pass


def _combine_group(batches: list[pa.RecordBatch], schema: pa.Schema) -> pa.Table:
    table = pa.Table.from_batches(batches, schema=schema)
    if len(batches) == 1:
        return table
    return table.combine_chunks()


def _row_groups(batches: Iterator[pa.RecordBatch], schema: pa.Schema, size: int) -> Iterator[pa.Table]:
    buffer: list[pa.RecordBatch] = []
    buffered_rows = 0
    for batch in batches:
        offset = 0
        total = batch.num_rows
        while offset < total:
            take = min(size - buffered_rows, total - offset)
            piece = batch if offset == 0 and take == total else batch.slice(offset, take)
            buffer.append(piece)
            buffered_rows += take
            offset += take
            if buffered_rows == size:
                ready = buffer
                buffer = []
                buffered_rows = 0
                group = _combine_group(ready, schema)
                del ready
                yield group
                del group
        del batch
    if buffered_rows:
        ready = buffer
        buffer = []
        group = _combine_group(ready, schema)
        del ready
        yield group
        del group


class ParquetConverter(BaseFormatConverter):
    def get_file_extension(self) -> str:
        return ".parquet"

    def get_format_name(self) -> str:
        return "Parquet"

    def _validate_partition_columns(self, partition_cols: list[str], schema: dict[str, Any]) -> None:
        available_columns = {col["name"] for col in normalize_schema_columns(schema)}
        for col in partition_cols:
            if col not in available_columns:
                raise ConversionError(
                    f"Partition column '{col}' not found in schema. Available columns: {sorted(available_columns)}"
                )

    def convert(
        self,
        source_files: list[Path],
        table_name: str,
        schema: dict[str, Any],
        options: ConversionOptions | None = None,
        progress_callback: Callable[[str, float], None] | None = None,
        *,
        partition_replacement_checksums: Mapping[str, str] | None = None,
        stage_dir: Path | None = None,
    ) -> ConversionResult:
        opts = options or ConversionOptions()

        self.validate_source_files(source_files)
        self.validate_schema(schema)

        if opts.partition_cols:
            self._validate_partition_columns(opts.partition_cols, schema)

        if progress_callback:
            progress_callback(f"Starting Parquet conversion for {table_name}", 0.0)

        try:
            arrow_schema = self._build_arrow_schema(schema, strict=opts.strict_schema)
        except SchemaError:
            raise
        except Exception as e:
            raise SchemaError(f"Failed to build Arrow schema: {e}") from e

        source_dir = source_files[0].parent
        output_dir = opts.output_dir if opts.output_dir else source_dir

        compression_map = {
            "snappy": "SNAPPY",
            "gzip": "GZIP",
            "zstd": "ZSTD",
            "none": None,
            None: None,
        }
        compression = compression_map.get(opts.compression, "SNAPPY")

        if opts.partition_cols:
            destination = output_dir / table_name
            resolved_destination = destination.resolve()
            for source in source_files:
                if source.resolve().is_relative_to(resolved_destination) or (
                    source.parent.resolve() / source.name
                ).is_relative_to(resolved_destination):
                    raise ConversionError(f"Partitioned Parquet destination contains a source file: {destination}")

            destination.parent.mkdir(parents=True, exist_ok=True)
            if stage_dir is not None:
                staged = stage_dir / table_name
                result = self._write_partitioned(
                    source_files=source_files,
                    schema=schema,
                    arrow_schema=arrow_schema,
                    table_name=table_name,
                    staged=staged,
                    destination=destination,
                    opts=opts,
                    compression=compression,
                    progress_callback=progress_callback,
                )
                result.metadata["_staged_path"] = str(staged)
                return result
            with tempfile.TemporaryDirectory(prefix=f".{destination.name}.stage-", dir=destination.parent) as staging:
                staged = Path(staging) / "dataset"
                result = self._write_partitioned(
                    source_files=source_files,
                    schema=schema,
                    arrow_schema=arrow_schema,
                    table_name=table_name,
                    staged=staged,
                    destination=destination,
                    opts=opts,
                    compression=compression,
                    progress_callback=progress_callback,
                )
                try:
                    _publish_partitioned(staged, destination, partition_replacement_checksums)
                except OSError as exc:
                    raise ConversionError(f"Failed to publish partitioned Parquet at {destination}: {exc}") from exc
            return result
        return self._write_single_file(
            source_files=source_files,
            schema=schema,
            arrow_schema=arrow_schema,
            table_name=table_name,
            output_dir=output_dir,
            opts=opts,
            compression=compression,
            progress_callback=progress_callback,
            stage_dir=stage_dir,
        )

    def _write_single_file_pyarrow(
        self,
        *,
        source_files: list[Path],
        output_path: Path,
        schema: dict[str, Any],
        arrow_schema: pa.Schema,
        opts: ConversionOptions,
        compression: str | None,
        progress_callback: Callable[[str, float], None] | None,
        source_line_counter: list[int] | None,
    ) -> int:
        writer_kwargs: dict[str, Any] = {
            "compression": compression,
            "use_dictionary": True,
            "write_statistics": True,
        }
        if opts.data_page_version is not None:
            writer_kwargs["data_page_version"] = opts.data_page_version

        rows_read = 0
        rows_written = 0
        row_group_target = opts.row_group_size

        def _count_rows() -> Iterator[pa.RecordBatch]:
            nonlocal rows_read
            for batch in self.iter_record_batches(
                source_files,
                schema,
                options=opts,
                progress_callback=progress_callback,
                progress_start=0.0,
                progress_end=0.8,
                source_line_counter=source_line_counter,
            ):
                rows_read += batch.num_rows
                yield batch

        try:
            with pq.ParquetWriter(output_path, arrow_schema, **writer_kwargs) as writer:
                writer.add_key_value_metadata({PARQUET_WRITER_METADATA_KEY: PARQUET_WRITER.encode()})
                for group in _row_groups(_count_rows(), arrow_schema, row_group_target):
                    if progress_callback and rows_written == 0:
                        progress_callback("Writing Parquet file", 0.9)
                    writer.write_table(group, row_group_size=row_group_target)
                    rows_written += group.num_rows
                    del group
                    pa.default_memory_pool().release_unused()

                if rows_written == 0:
                    if progress_callback:
                        progress_callback("Writing Parquet file", 0.9)
                    writer.write_table(pa.Table.from_pylist([], schema=arrow_schema), row_group_size=row_group_target)
        except ConversionError:
            if output_path.exists():
                with contextlib.suppress(Exception):
                    output_path.unlink()
            raise
        except Exception as e:
            if output_path.exists():
                with contextlib.suppress(Exception):
                    output_path.unlink()
            raise ConversionError(f"Failed to write Parquet file: {e}") from e
        return rows_read

    def _write_single_file(
        self,
        source_files: list[Path],
        schema: dict[str, Any],
        arrow_schema: pa.Schema,
        table_name: str,
        output_dir: Path,
        opts: ConversionOptions,
        compression: str | None,
        progress_callback: Callable[[str, float], None] | None,
        stage_dir: Path | None = None,
    ) -> ConversionResult:
        column_names = list(arrow_schema.names)
        destination = output_dir / f"{table_name}.parquet"
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_path = (stage_dir / f"{table_name}.parquet") if stage_dir is not None else destination

        source_line_counter = [0] if (opts.validate_row_count and opts.expected_row_count is None) else None
        rows_read = self._write_single_file_pyarrow(
            source_files=source_files,
            output_path=write_path,
            schema=schema,
            arrow_schema=arrow_schema,
            opts=opts,
            compression=compression,
            progress_callback=progress_callback,
            source_line_counter=source_line_counter,
        )
        expected_source_rows = (
            opts.expected_row_count
            if opts.expected_row_count is not None
            else (source_line_counter[0] if source_line_counter is not None else rows_read)
        )

        source_size = self.calculate_file_size(source_files)
        output_size = write_path.stat().st_size
        parquet_meta = pq.read_metadata(write_path)

        if opts.validate_row_count:
            try:
                self._verify_inline_row_count(
                    expected_rows=expected_source_rows,
                    written_rows=parquet_meta.num_rows,
                    table_name=table_name,
                )
                if rows_read != expected_source_rows:
                    self._verify_inline_row_count(
                        expected_rows=expected_source_rows,
                        written_rows=rows_read,
                        table_name=table_name,
                    )
            except ConversionError:
                if write_path.exists():
                    with contextlib.suppress(Exception):
                        write_path.unlink()
                raise

        metadata: dict[str, Any] = {
            "row_groups": parquet_meta.num_row_groups,
            "compression": opts.compression,
            "num_columns": len(column_names),
            "partitioned": False,
            "parquet_writer": PARQUET_WRITER,
        }
        if source_line_counter is not None:
            metadata["measured_source_row_count"] = source_line_counter[0]
        if stage_dir is not None:
            metadata["_staged_path"] = str(write_path)
            metadata["parquet_sha256"] = {".": file_checksum(write_path)}

        if progress_callback:
            progress_callback(f"Conversion complete: {rows_read:,} rows", 1.0)

        source_format = self._detect_source_format(source_files)

        return ConversionResult(
            output_files=[destination],
            row_count=rows_read,
            source_size_bytes=source_size,
            output_size_bytes=output_size,
            metadata=metadata,
            source_format=source_format,
            converted_at=self.get_current_timestamp(),
            conversion_options={
                "compression": opts.compression,
                "row_group_size": opts.row_group_size,
                "merge_shards": opts.merge_shards,
                "partition_cols": opts.partition_cols,
                "validate_row_count": opts.validate_row_count,
            },
        )

    def _write_partitioned(
        self,
        source_files: list[Path],
        schema: dict[str, Any],
        arrow_schema: pa.Schema,
        table_name: str,
        staged: Path,
        destination: Path,
        opts: ConversionOptions,
        compression: str | None,
        progress_callback: Callable[[str, float], None] | None,
    ) -> ConversionResult:
        staged.mkdir()

        rows_read = 0
        source_line_counter = [0] if (opts.validate_row_count and opts.expected_row_count is None) else None
        partition_values: dict[str, set[Any]] = {col: set() for col in opts.partition_cols}

        def _stream_batches() -> Iterator[pa.RecordBatch]:
            nonlocal rows_read
            for batch in self.iter_record_batches(
                source_files,
                schema,
                options=opts,
                progress_callback=progress_callback,
                progress_start=0.0,
                progress_end=0.8,
                source_line_counter=source_line_counter,
            ):
                rows_read += batch.num_rows
                for col in opts.partition_cols:
                    partition_values[col].update(batch.column(col).unique().to_pylist())
                yield batch

        try:
            if progress_callback:
                progress_callback(
                    f"Writing partitioned Parquet (by {', '.join(opts.partition_cols)})",
                    0.9,
                )

            partition_fields = [arrow_schema.field(col) for col in opts.partition_cols]
            partitioning = ds.partitioning(pa.schema(partition_fields), flavor="hive")
            batch_reader = pa.RecordBatchReader.from_batches(arrow_schema, _stream_batches())

            ds.write_dataset(
                batch_reader,
                staged,
                format="parquet",
                partitioning=partitioning,
                basename_template="part-{i}.parquet",
                preserve_order=True,
                min_rows_per_group=opts.row_group_size,
                max_rows_per_group=opts.row_group_size,
                file_options=ds.ParquetFileFormat().make_write_options(
                    compression=compression,
                    write_statistics=True,
                    **({"data_page_version": opts.data_page_version} if opts.data_page_version else {}),
                ),
            )

        except ConversionError:
            raise
        except Exception as e:
            raise ConversionError(f"Failed to write partitioned Parquet: {e}") from e

        output_files = sorted(staged.rglob("*.parquet"))

        source_size = self.calculate_file_size(source_files)
        output_size = sum(f.stat().st_size for f in output_files)

        if opts.validate_row_count:
            written_rows = sum(pq.read_metadata(f).num_rows for f in output_files)
            expected_rows = (
                opts.expected_row_count
                if opts.expected_row_count is not None
                else (source_line_counter[0] if source_line_counter is not None else rows_read)
            )
            self._verify_inline_row_count(expected_rows=expected_rows, written_rows=written_rows, table_name=table_name)
            if rows_read != expected_rows:
                self._verify_inline_row_count(
                    expected_rows=expected_rows, written_rows=rows_read, table_name=table_name
                )

        checksums = {path.relative_to(staged).as_posix(): file_checksum(path) for path in output_files}
        receipt = (json.dumps(checksums, sort_keys=True) + "\n").encode()
        (staged / _PARTITION_RECEIPT).write_bytes(receipt)
        output_size += len(receipt)
        partition_counts = {col: len(vals) for col, vals in partition_values.items()}

        metadata = {
            "compression": opts.compression,
            "num_columns": len(arrow_schema),
            "parquet_writer": PARTITIONED_PARQUET_WRITER,
            "partitioned": True,
            "partition_cols": opts.partition_cols,
            "partition_counts": partition_counts,
            "num_files": len(output_files),
            "parquet_sha256": checksums,
            "table_path": str(destination),
        }
        if source_line_counter is not None:
            metadata["measured_source_row_count"] = source_line_counter[0]

        if progress_callback:
            progress_callback(
                f"Conversion complete: {rows_read:,} rows across {len(output_files)} files",
                1.0,
            )

        source_format = self._detect_source_format(source_files)

        return ConversionResult(
            output_files=[destination],
            row_count=rows_read,
            source_size_bytes=source_size,
            output_size_bytes=output_size,
            metadata=metadata,
            source_format=source_format,
            converted_at=self.get_current_timestamp(),
            conversion_options={
                "compression": opts.compression,
                "row_group_size": opts.row_group_size,
                "merge_shards": opts.merge_shards,
                "partition_cols": opts.partition_cols,
                "validate_row_count": opts.validate_row_count,
            },
        )
