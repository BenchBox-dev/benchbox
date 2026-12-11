from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.data_organization.config import DataOrganizationConfig
    from benchbox.utils.format_converters.base import ConversionOptions
    from benchbox.utils.native_datagen import NativeGeneration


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


class NativeOrganizationMixin:
    _data_organization_config: DataOrganizationConfig | None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._data_organization_config = pop_data_organization_config(kwargs, type(self).__module__)
        super().__init__(*args, **kwargs)

    def _finish_native_table(self, table_name: str, table: pa.Table) -> pa.Table:
        return table

    def _organize_native_tables(
        self,
        output_dir: Path,
        generation: NativeGeneration,
        schemas: Mapping[str, Mapping[str, Any]],
        source_options: ConversionOptions,
    ) -> dict[str, Path]:
        from benchbox.core.data_organization.sorting import SortedParquetWriter
        from benchbox.utils.format_converters.base import normalize_schema_columns

        config = self._data_organization_config
        assert config is not None
        registry = {
            table: {"name": table, "columns": normalize_schema_columns(dict(schema))}
            for table, schema in schemas.items()
        }
        writer = SortedParquetWriter(
            config, schema_registry=registry, source_options=source_options, finish_table=self._finish_native_table
        )
        paths = {table: file.path for table, file in generation.files.items()}
        for table, file in generation.files.items():
            if (
                config.get_sort_columns_for_table(table)
                or config.get_partition_columns_for_table(table)
                or config.get_cluster_columns_for_table(table)
            ):
                paths[table] = writer.write_sorted_parquet(table, [file.path], output_dir)
        return paths
