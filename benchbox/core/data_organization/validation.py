from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from typing import Any

from benchbox.core.data_organization.clustering import ZOrderClusterer
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.utils.format_converters.base import normalize_schema_columns

_CLUSTERING_METHODS = ("hilbert", "z_order")
_INTEGER_TYPES = frozenset(
    {"BIGINT", "BOOL", "BOOLEAN", "HUGEINT", "INT", "INT16", "INT32", "INT64", "INT8", "INTEGER", "SMALLINT", "TINYINT"}
)
_Z_ORDER_KEY_BITS = 64


def _resolve(name: str, candidates: Iterable[str], kind: str, scope: str) -> str:
    available = list(candidates)
    if name in available:
        return name
    matches = [candidate for candidate in available if candidate.lower() == name.lower()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"{kind} '{name}' is ambiguous in {scope}: matches {sorted(matches)}")
    raise ValueError(f"Unknown {kind} '{name}' in {scope}. Available: {sorted(available)}")


def _schema_columns(schema: Mapping[str, Any]) -> dict[str, str]:
    return {str(column["name"]): str(column["type"]) for column in normalize_schema_columns(dict(schema))}


def _integer_like(sql_type: str) -> bool:
    words = sql_type.upper().split("(")[0].split()
    return bool(words) and words[0] in _INTEGER_TYPES


def _resolve_table_keys(mapping: Mapping[str, Any], tables: Collection[str], setting: str) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for key, value in mapping.items():
        table = _resolve(key, tables, "table", f"{setting}")
        if table in resolved:
            raise ValueError(f"{setting} names table '{table}' more than once")
        resolved[table] = value
    return resolved


def _check_clustering(table: str, method: str, columns: list[str], types: Mapping[str, str]) -> None:
    if method not in _CLUSTERING_METHODS:
        raise ValueError(
            f"Invalid clustering method '{method}' for table '{table}'. Must be one of {list(_CLUSTERING_METHODS)}"
        )
    if method == "hilbert":
        if len(columns) != 2:
            raise ValueError(f"Hilbert clustering for table '{table}' requires exactly 2 columns, got {len(columns)}")
    else:
        width = ZOrderClusterer().bits * len(columns)
        if width > _Z_ORDER_KEY_BITS:
            raise ValueError(
                f"Z-order clustering for table '{table}' supports at most "
                f"{_Z_ORDER_KEY_BITS // ZOrderClusterer().bits} columns, got {len(columns)}"
            )
    unsupported = [column for column in columns if not _integer_like(types[column])]
    if unsupported:
        raise ValueError(
            f"{method} clustering for table '{table}' supports integer/boolean columns only; unsupported: {unsupported}"
        )


def resolve_data_organization(
    config: DataOrganizationConfig,
    schemas: Mapping[str, Mapping[str, Any]],
    tables: Collection[str] | None = None,
) -> DataOrganizationConfig:
    declared = {table: _schema_columns(schema) for table, schema in schemas.items()}
    names = list(declared)
    scope = names if tables is None else [table for table in names if table in set(tables)]

    table_sorts = _resolve_table_keys(config.table_configs, names, "table_configs")
    table_partitions = _resolve_table_keys(config.table_partition_configs, names, "table_partition_configs")
    table_clusters = _resolve_table_keys(config.table_cluster_configs, names, "table_cluster_configs")
    table_methods = _resolve_table_keys(config.table_clustering_methods, names, "table_clustering_methods")

    def columns_of(table: str, requested: Iterable[str], setting: str) -> list[str]:
        return [_resolve(column, declared[table], "column", f"{setting} for table '{table}'") for column in requested]

    def sort_of(table: str, requested: list[SortColumn], setting: str) -> list[SortColumn]:
        resolved = columns_of(table, [column.name for column in requested], setting)
        return [replace(column, name=name) for column, name in zip(requested, resolved, strict=True)]

    resolved_sorts = {table: sort_of(table, cols, "table_configs") for table, cols in table_sorts.items()}
    resolved_partitions = {
        table: columns_of(table, cols, "table_partition_configs") for table, cols in table_partitions.items()
    }
    resolved_clusters = {
        table: columns_of(table, cols, "table_cluster_configs") for table, cols in table_clusters.items()
    }
    for table in scope:
        if table not in resolved_sorts and config.sort_columns:
            resolved_sorts[table] = sort_of(table, config.sort_columns, "sort_columns")
        if table not in resolved_partitions and config.partition_by:
            resolved_partitions[table] = columns_of(table, config.partition_by, "partition_by")
        if table not in resolved_clusters and config.cluster_by:
            resolved_clusters[table] = columns_of(table, config.cluster_by, "cluster_by")

    for table in set(resolved_clusters) | set(table_methods):
        cluster = resolved_clusters.get(table, [])
        method = table_methods.get(table, config.clustering_method)
        if table in table_methods and not cluster:
            raise ValueError(
                f"table_clustering_methods sets '{method}' for table '{table}' which has no cluster columns"
            )
        if cluster:
            _check_clustering(table, method, cluster, declared[table])

    return replace(
        config,
        sort_columns=[],
        partition_by=[],
        cluster_by=[],
        table_configs=resolved_sorts,
        table_partition_configs=resolved_partitions,
        table_cluster_configs=resolved_clusters,
        table_clustering_methods=dict(table_methods),
    )
