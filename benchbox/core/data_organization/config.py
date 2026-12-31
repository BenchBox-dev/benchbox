from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

from benchbox.utils.native_datagen import PARQUET_ROW_GROUP_ROWS

_T = TypeVar("_T")


def _table_keys(values: dict[str, _T]) -> dict[str, _T]:
    if not isinstance(values, dict):
        raise ValueError("Expected a mapping from table names to organization settings")
    normalized: dict[str, _T] = {}
    for name, value in values.items():
        if not isinstance(name, str) or not name.strip() or name.casefold() in normalized:
            raise ValueError(f"Invalid or ambiguous organization table: {name!r}")
        normalized[name.casefold()] = value
    return normalized


def _check_names(names: list[str]) -> None:
    if not isinstance(names, list) or any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("Organization columns must be a list of nonempty names")
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError(f"Duplicate organization columns: {names}")


def parse_file_layout(text: str) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    partitions: dict[str, list[str]] = {}
    ordered: dict[str, dict[str, list[str]]] = {"sort": {}, "cluster": {}}
    names = {"parts": "parts", "max-partitions": "max_partitions"}
    for item in text.split(","):
        key, _, value = (part.strip() for part in item.partition("="))
        table, _, column = (part.strip() for part in value.partition("."))
        if key == "partition" and table and column:
            partitions.setdefault(table.casefold(), []).append(column)
        elif key in ordered and table and column:
            ordered[key].setdefault(table.casefold(), []).append(column)
        elif key in names and value.isascii() and value.isdigit() and int(value) > 0 and names[key] not in settings:
            settings[names[key]] = int(value)
        else:
            raise ValueError(
                f"Invalid file layout {item.strip()!r}: expected partition=, sort= or cluster=TABLE.COLUMN, "
                "and at most one each of parts=N and max-partitions=N"
            )
    for columns in (*partitions.values(), *ordered["sort"].values(), *ordered["cluster"].values()):
        _check_names(columns)
    if ordered["sort"]:
        settings["table_configs"] = {
            t: [{"name": c, "order": "asc"} for c in cols] for t, cols in ordered["sort"].items()
        }
    if ordered["cluster"]:
        settings["table_cluster_configs"] = ordered["cluster"]
    if partitions:
        return {**settings, "table_partition_configs": partitions, "physical_partitioning": True}
    if "max_partitions" in settings:
        raise ValueError("max-partitions requires partition=TABLE.COLUMN")
    return settings


class SortOrder(Enum):
    ASC = "asc"
    DESC = "desc"

    @classmethod
    def from_string(cls, value: str) -> SortOrder:
        try:
            return cls(value.lower())
        except ValueError:
            raise ValueError(f"Invalid sort order: '{value}'. Must be 'asc' or 'desc'.") from None


@dataclass(frozen=True)
class SortColumn:
    name: str
    order: SortOrder = SortOrder.ASC

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Sort column name cannot be empty")
        if not isinstance(self.order, SortOrder):
            raise ValueError(f"Invalid sort order: {self.order!r}")

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "order": self.order.value}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SortColumn:
        if not isinstance(data, dict) or "name" not in data:
            raise ValueError("Sort column requires 'name' field")
        if data.keys() - {"name", "order"}:
            raise ValueError(f"Unknown sort column settings: {data.keys() - {'name', 'order'}}")
        order = SortOrder.from_string(data.get("order", "asc"))
        return cls(name=data["name"], order=order)


@dataclass
class DataOrganizationConfig:
    sort_columns: list[SortColumn] = field(default_factory=list)
    partition_by: list[str] = field(default_factory=list)
    cluster_by: list[str] = field(default_factory=list)
    clustering_method: str = "z_order"
    output_format: str | None = None
    row_group_size: int = PARQUET_ROW_GROUP_ROWS
    compression: str | None = None
    physical_partitioning: bool = False
    parts: int = 1
    max_partitions: int = 1024
    table_configs: dict[str, list[SortColumn]] = field(default_factory=dict)
    table_partition_configs: dict[str, list[str]] = field(default_factory=dict)
    table_cluster_configs: dict[str, list[str]] = field(default_factory=dict)
    table_clustering_methods: dict[str, str] = field(default_factory=dict)
    converted_tables: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        self.output_format_chosen = self.output_format is not None
        self.output_format = self.output_format or "parquet"
        self.compression_chosen = self.compression is not None
        if self.compression is None:
            self.compression = "none" if self.output_format == "text" else "zstd"
        if type(self.row_group_size) is not int or self.row_group_size <= 0:
            raise ValueError(f"row_group_size must be positive, got {self.row_group_size}")
        for name in ("parts", "max_partitions"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer, got {value!r}")
        if type(self.physical_partitioning) is not bool:
            raise ValueError(f"physical_partitioning must be a bool, got {self.physical_partitioning!r}")

        self.table_configs = _table_keys(self.table_configs)
        self.table_partition_configs = _table_keys(self.table_partition_configs)
        self.table_cluster_configs = _table_keys(self.table_cluster_configs)
        self.table_clustering_methods = _table_keys(self.table_clustering_methods)
        for names in (
            self.partition_by,
            self.cluster_by,
            *self.table_partition_configs.values(),
            *self.table_cluster_configs.values(),
        ):
            _check_names(names)
        for columns in (self.sort_columns, *self.table_configs.values()):
            if not isinstance(columns, list) or any(not isinstance(col, SortColumn) for col in columns):
                raise ValueError("Expected a list of sort columns")
            _check_names([col.name for col in columns])

        valid_compressions = {"snappy", "gzip", "zstd", "none"}
        if self.compression not in valid_compressions:
            raise ValueError(f"Invalid compression: '{self.compression}'. Must be one of {sorted(valid_compressions)}")

        valid_methods = {"z_order", "hilbert"}
        for method in (self.clustering_method, *self.table_clustering_methods.values()):
            if method not in valid_methods:
                raise ValueError(f"Invalid clustering_method: '{method}'. Must be one of {sorted(valid_methods)}")
        valid_output_formats = {"parquet", "delta", "iceberg", "text"}
        if self.output_format not in valid_output_formats:
            raise ValueError(
                f"Invalid output_format: '{self.output_format}'. Must be one of {sorted(valid_output_formats)}"
            )

    def resolved(
        self, schemas: Mapping[str, Mapping[str, Any]], tables: Collection[str] | None = None
    ) -> DataOrganizationConfig:
        from benchbox.core.data_organization.validation import resolve_data_organization

        return resolve_data_organization(self, schemas, tables)

    @property
    def has_sorting(self) -> bool:
        return (
            bool(self.sort_columns)
            or bool(self.table_configs)
            or bool(self.partition_by)
            or bool(self.table_partition_configs)
            or bool(self.cluster_by)
            or bool(self.table_cluster_configs)
        )

    def get_sort_columns_for_table(self, table_name: str) -> list[SortColumn]:
        return self.table_configs.get(table_name.casefold(), self.sort_columns)

    def get_partition_columns_for_table(self, table_name: str) -> list[str]:
        return self.table_partition_configs.get(table_name.casefold(), self.partition_by)

    def get_cluster_columns_for_table(self, table_name: str) -> list[str]:
        return self.table_cluster_configs.get(table_name.casefold(), self.cluster_by)

    def get_clustering_method_for_table(self, table_name: str) -> str:
        return self.table_clustering_methods.get(table_name.casefold(), self.clustering_method)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "compression": self.compression,
            "row_group_size": self.row_group_size,
        }
        if self.sort_columns:
            result["sort_columns"] = [sc.to_dict() for sc in self.sort_columns]
        if self.partition_by:
            result["partition_by"] = list(self.partition_by)
        if self.cluster_by:
            result["cluster_by"] = list(self.cluster_by)
        if self.clustering_method != "z_order":
            result["clustering_method"] = self.clustering_method
        if self.output_format_chosen or self.output_format != "parquet":
            result["output_format"] = self.output_format
        if self.physical_partitioning:
            result["physical_partitioning"] = True
        if self.parts != 1:
            result["parts"] = self.parts
        if self.max_partitions != 1024:
            result["max_partitions"] = self.max_partitions
        if self.table_configs:
            result["table_configs"] = {
                table: [sc.to_dict() for sc in cols] for table, cols in self.table_configs.items()
            }
        if self.table_partition_configs:
            result["table_partition_configs"] = {
                table: list(cols) for table, cols in self.table_partition_configs.items()
            }
        if self.table_cluster_configs:
            result["table_cluster_configs"] = {table: list(cols) for table, cols in self.table_cluster_configs.items()}
        if self.table_clustering_methods:
            result["table_clustering_methods"] = dict(self.table_clustering_methods)
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DataOrganizationConfig:
        if not isinstance(data, dict):
            raise ValueError("Data organization must be a JSON object")
        values = dict(data)
        if unknown := values.keys() - (cls.__dataclass_fields__.keys() - {"converted_tables"}):
            raise ValueError(f"Unknown data organization settings: {sorted(unknown)}")
        values["sort_columns"] = [SortColumn.from_dict(sc) for sc in data.get("sort_columns", [])]
        values["table_configs"] = {
            table: [SortColumn.from_dict(sc) for sc in cols]
            for table, cols in _table_keys(data.get("table_configs", {})).items()
        }
        return cls(**values)
