from __future__ import annotations

import json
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
    if config is None and not raw_config:
        return None
    from benchbox.core.data_organization.config import DataOrganizationConfig

    if isinstance(config, DataOrganizationConfig):
        return config
    try:
        return DataOrganizationConfig.from_dict(json.loads(raw_config) if raw_config else config)
    except (ValueError, TypeError, AttributeError) as exc:
        source = DATA_ORGANIZATION_ENV if raw_config else "data_organization"
        raise ValueError(f"{logger_name}: invalid {source}: {exc}") from exc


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
