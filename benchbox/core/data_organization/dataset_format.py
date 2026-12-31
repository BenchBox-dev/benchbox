from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.utils.native_datagen import OPEN_TABLE_FORMATS, TEXT_TABLE_FORMATS, requested_layouts
from benchbox.utils.path_utils import DATASET_LAYOUT_SUFFIX


def dataset_table_format(benchmark: Any, options: Mapping[str, Any]) -> str | None:
    named = str(options.get("table_format") or "").strip().lower()
    if named in TEXT_TABLE_FORMATS:
        named = ""

    for config in requested_layouts(benchmark):
        if isinstance(config, Mapping):
            config = DataOrganizationConfig.from_dict(dict(config))
        if not isinstance(config, DataOrganizationConfig) or config.output_format == "text":
            continue
        if any(
            (
                config.sort_columns,
                config.partition_by,
                config.cluster_by,
                config.table_configs,
                config.table_partition_configs,
                config.table_cluster_configs,
            )
        ):
            return f"{named or config.output_format}{DATASET_LAYOUT_SUFFIX}"
        if not named and config.output_format in OPEN_TABLE_FORMATS:
            return config.output_format
    if named and options.get("table_format_partition_cols"):
        return f"{named}{DATASET_LAYOUT_SUFFIX}"
    return named or None
