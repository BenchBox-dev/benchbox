from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from typing import Any

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.utils.format_converters.base import normalize_schema_columns

_CLUSTERING_SCALAR_TYPES = frozenset(
    {
        "BIGINT",
        "BOOL",
        "BOOLEAN",
        "CHAR",
        "CHARACTER",
        "DATE",
        "DATETIME",
        "DECIMAL",
        "HUGEINT",
        "INT",
        "INT16",
        "INT32",
        "INT64",
        "INT8",
        "INTEGER",
        "NUMERIC",
        "SMALLINT",
        "STRING",
        "TEXT",
        "TIMESTAMP",
        "TINYINT",
        "UBIGINT",
        "UINT16",
        "UINT32",
        "UINT64",
        "UINT8",
        "UINTEGER",
        "USMALLINT",
        "UTINYINT",
        "VARCHAR",
    }
)
_MAX_CLUSTERING_COLUMNS = 16


def _resolve(name: str, candidates: Iterable[str], kind: str, scope: str) -> str:
    folded = name.casefold()
    matches = [candidate for candidate in candidates if candidate.casefold() == folded]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"{kind} '{name}' is ambiguous in {scope}: matches {sorted(matches)}")
    raise ValueError(f"Unknown {kind} '{name}' in {scope}. Available: {sorted(candidates)}")


def _schema_columns(schema: Mapping[str, Any]) -> dict[str, str]:
    return {str(column["name"]): str(column["type"]) for column in normalize_schema_columns(dict(schema))}


def _clustering_type_supported(sql_type: str) -> bool:
    words = sql_type.upper().split("(")[0].split()
    return bool(words) and words[0] in _CLUSTERING_SCALAR_TYPES


def _resolve_table_keys(mapping: Mapping[str, Any], tables: Collection[str], setting: str) -> dict[str, Any]:
    return {_resolve(key, tables, "table", setting): value for key, value in mapping.items()}


def _check_cluster_combination(
    table: str, sort: list[SortColumn] | None, partition: list[str] | None, physical_partitioning: bool
) -> None:
    if sort:
        raise ValueError(f"Table '{table}' cannot specify both sort and clustering")
    if partition and not physical_partitioning:
        raise ValueError(
            f"Table '{table}' cannot combine partition columns with clustering unless physical_partitioning is "
            "enabled with output_format 'delta' or 'iceberg'"
        )


def _check_clustering(table: str, method: str, columns: list[str], types: Mapping[str, str]) -> None:
    if len(columns) > _MAX_CLUSTERING_COLUMNS:
        raise ValueError(
            f"{method} clustering for table '{table}' supports at most {_MAX_CLUSTERING_COLUMNS} columns, got {len(columns)}"
        )
    if method == "hilbert" and len(columns) < 2:
        raise ValueError(f"Hilbert clustering for table '{table}' requires at least 2 columns, got {len(columns)}")
    unsupported = [column for column in columns if not _clustering_type_supported(types[column])]
    if unsupported:
        raise ValueError(
            f"{method} clustering for table '{table}' supports integer, boolean, decimal, date, timestamp, "
            f"and string columns only; unsupported: {unsupported}"
        )


def resolve_data_organization(
    config: DataOrganizationConfig,
    schemas: Mapping[str, Mapping[str, Any]],
    tables: Collection[str] | None = None,
) -> DataOrganizationConfig:
    declared = {table: _schema_columns(schema) for table, schema in schemas.items()}
    names = list(declared)
    scope = names if tables is None else tables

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

    for table, columns in resolved_clusters.items():
        if columns:
            _check_cluster_combination(
                table, resolved_sorts.get(table), resolved_partitions.get(table), config.physical_partitioning
            )

    for table in set(resolved_clusters) | set(table_methods):
        cluster = resolved_clusters.get(table, [])
        method = table_methods.get(table, config.clustering_method)
        if table in table_methods and not cluster:
            raise ValueError(
                f"table_clustering_methods sets '{method}' for table '{table}' which has no cluster columns"
            )
        if cluster:
            _check_clustering(table, method, cluster, declared[table])

    if config.physical_partitioning:
        if config.output_format == "parquet":
            raise ValueError(
                "physical_partitioning is not supported with Parquet output; use output_format 'delta' or 'iceberg', "
                "or leave physical_partitioning=False for sort-prefix ordering"
            )
        if not resolved_partitions:
            raise ValueError("physical_partitioning=True requires at least one partition column")

    if config.output_format == "delta":
        organized_tables = set(resolved_sorts) | set(resolved_partitions) | set(resolved_clusters)
        for table in sorted(organized_tables):
            time_cols = [
                col
                for col, sql_type in declared[table].items()
                if sql_type.upper().split("(")[0].split()[:1] == ["TIME"]
            ]
            if time_cols:
                raise ValueError(
                    f"Delta Lake output does not support typed TIME columns on table '{table}' ({time_cols}); "
                    "use Parquet or Iceberg instead"
                )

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
