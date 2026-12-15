from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

if TYPE_CHECKING:
    from benchbox.core.data_organization.config import DataOrganizationConfig
    from benchbox.utils.native_datagen import NativeGeneration, NativeLibraryRequest


def pop_data_organization_config(kwargs: dict[str, Any], logger_name: str) -> DataOrganizationConfig | None:
    config = kwargs.pop("data_organization", None)
    raw_config = os.getenv(DATA_ORGANIZATION_ENV) if config is None else None
    if not isinstance(config, dict) and not raw_config:
        return config
    from benchbox.core.data_organization.config import DataOrganizationConfig

    if isinstance(config, dict):
        return DataOrganizationConfig.from_dict(config)
    try:
        return DataOrganizationConfig.from_dict(json.loads(str(raw_config)))
    except Exception as exc:
        logging.getLogger(logger_name).warning("Ignoring invalid %s: %s", DATA_ORGANIZATION_ENV, exc)
        return None


def generate_native_organized_parquet(
    request: NativeLibraryRequest,
    output_dir: Path,
    config: DataOrganizationConfig,
    schemas: Mapping[str, Mapping[str, Any]],
) -> tuple[NativeGeneration, dict[str, Path]]:
    from benchbox.core.data_organization.sorting import SortedParquetWriter
    from benchbox.utils.native_datagen import NativeGeneration, write_native_tables

    organized = [
        table
        for table in schemas
        if config.get_sort_columns_for_table(table)
        or config.get_partition_columns_for_table(table)
        or config.get_cluster_columns_for_table(table)
    ]
    if not organized:
        generation = write_native_tables(
            request.benchmark, request.scale_factor, output_dir, options=request.options, seed=request.seed
        )
        if set(generation.files) != set(schemas):
            raise DatagenBackendError(f"Expected native delimited tables {list(schemas)}, got {list(generation.files)}")
        return generation, {table: file.path for table, file in generation.files.items()}

    with tempfile.TemporaryDirectory(prefix=".library-", dir=output_dir) as directory:
        scratch = Path(directory)
        library = write_native_tables(
            request.benchmark,
            request.scale_factor,
            scratch,
            table_format="parquet",
            options=request.options,
            seed=request.seed,
            tables=organized,
        )
        if set(library.files) != set(organized):
            raise DatagenBackendError(f"Expected native Parquet tables {organized}, got {list(library.files)}")
        writer = SortedParquetWriter(config, schema_registry=dict(schemas))
        staged = {
            table: writer.write_sorted_from_parquet(table, file.path, scratch / "organized")
            for table, file in library.files.items()
        }
        remaining = [table for table in schemas if table not in library.files]
        plain = (
            write_native_tables(
                request.benchmark,
                request.scale_factor,
                output_dir,
                options=request.options,
                seed=request.seed,
                tables=remaining,
            ).files
            if remaining
            else {}
        )
        if set(plain) != set(remaining):
            raise DatagenBackendError(f"Expected native delimited tables {remaining}, got {list(plain)}")
        paths = {table: file.path for table, file in plain.items()}
        paths.update({table: path.replace(output_dir / path.name) for table, path in staged.items()})
        return NativeGeneration(library.version, {**plain, **library.files}), paths


class NativeOrganizationMixin:
    native_library_nullability = False
    _data_organization_config: DataOrganizationConfig | None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._data_organization_config = pop_data_organization_config(kwargs, type(self).__module__)
        super().__init__(*args, **kwargs)

    def _organize_native_tables(
        self,
        output_dir: Path,
        generation: NativeGeneration,
        schemas: Mapping[str, Mapping[str, Any]],
        request: NativeLibraryRequest,
    ) -> dict[str, Path]:
        from benchbox.core.data_organization.sorting import SortedParquetWriter
        from benchbox.utils.native_datagen import write_native_tables

        config = self._data_organization_config
        assert config is not None
        paths = {table: file.path for table, file in generation.files.items()}
        reordered = [
            table
            for table in generation.files
            if config.get_sort_columns_for_table(table)
            or config.get_partition_columns_for_table(table)
            or config.get_cluster_columns_for_table(table)
        ]
        if not reordered:
            return paths
        output_dir.mkdir(parents=True, exist_ok=True)
        writer = SortedParquetWriter(config, schema_registry=None if self.native_library_nullability else dict(schemas))
        with tempfile.TemporaryDirectory(prefix=".library-", dir=output_dir) as scratch:
            library = write_native_tables(
                request.benchmark,
                request.scale_factor,
                Path(scratch),
                table_format="parquet",
                options=request.options,
                seed=request.seed,
                tables=reordered,
            )
            mismatched = {
                table: (library.files[table].rows, generation.files[table].rows)
                for table in reordered
                if library.files[table].rows != generation.files[table].rows
            }
            if mismatched:
                raise DatagenBackendError(f"benchbox-datagen Parquet and delimited row counts differ: {mismatched}")
            for table in reordered:
                paths[table] = writer.write_sorted_from_parquet(table, library.files[table].path, output_dir)
        return paths
