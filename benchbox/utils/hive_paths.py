from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote

from benchbox.utils.duckdb_paths import duckdb_path_list

HIVE_PARQUET_PLATFORMS = frozenset({"duckdb", "polars", "polars-df", "pandas", "pandas-df"})
HIVE_NULL_PARTITION = "__HIVE_DEFAULT_PARTITION__"


def hive_partition_keys(path: Path) -> tuple[str, ...]:
    keys: list[str] = []
    for parent in path.parents:
        name, separator, _ = parent.name.partition("=")
        if not separator or not name:
            break
        keys.append(unquote(name))
    return tuple(reversed(keys))


def hive_null_keys(path: Path) -> set[str]:
    suffix = f"={HIVE_NULL_PARTITION}"
    return {unquote(folder.removesuffix(suffix)) for folder in path.parent.parts if folder.endswith(suffix)}


def hive_key_types(paths: Sequence[Path], columns: Mapping[str, str]) -> dict[str, str]:
    declared = {name.casefold(): type_name for name, type_name in columns.items()}
    found = {hive_partition_keys(path) for path in paths}
    if len(found) != 1:
        if any(found):
            raise ValueError(f"Parquet files mix partition layouts: {sorted(found)}")
        return {}
    return {key: declared[key.casefold()] for key in found.pop() if key.casefold() in declared}


def hive_table_root(path: Path) -> Path:
    return path.parents[len(hive_partition_keys(path))]


def outer_hive_keys(paths: Sequence[Path], columns: Iterable[str]) -> list[str]:
    keys = list(
        dict.fromkeys(
            folder.partition("=")[0] for path in paths for folder in hive_table_root(path).parts if "=" in folder
        )
    )
    declared = {name.casefold() for name in columns}
    clashes = [key for key in keys if unquote(key).casefold() in declared]
    if clashes:
        raise ValueError(
            f"A folder above {hive_table_root(paths[0])} is named like a column ({', '.join(clashes)}), "
            "so a Hive read would replace that column with the folder value. Move the data to another folder."
        )
    return keys


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def hive_parquet_select(file_paths: Sequence[Path], columns: Mapping[str, str]) -> str | None:
    key_types = hive_key_types(file_paths, columns)
    if not key_types:
        return None
    outer_hive_keys(file_paths, columns)
    names = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
    types = ", ".join(f"{_sql_literal(key)}: {_sql_literal(type_name)}" for key, type_name in key_types.items())
    return f"SELECT {names} FROM read_parquet({duckdb_path_list(file_paths)}, hive_partitioning=true, hive_types={{{types}}})"


def supports_hive_parquet(platform: str | None) -> bool:
    return platform is None or platform.strip().lower() in HIVE_PARQUET_PLATFORMS


def require_hive_parquet_support(platform: str | None, tables: Mapping[str, Iterable[Path]]) -> None:
    if supports_hive_parquet(platform):
        return
    partitioned = sorted(
        table
        for table, paths in tables.items()
        if any(path.suffix == ".parquet" and hive_partition_keys(path) for path in paths)
    )
    if partitioned:
        raise ValueError(
            f"{platform} cannot load Hive-partitioned Parquet ({', '.join(partitioned)}): the partition columns are "
            f"stored only in directory names. Use one of {', '.join(sorted(HIVE_PARQUET_PLATFORMS))}, "
            "or generate without file partitioning."
        )


__all__ = [
    "HIVE_PARQUET_PLATFORMS",
    "hive_key_types",
    "hive_null_keys",
    "hive_parquet_select",
    "hive_partition_keys",
    "hive_table_root",
    "outer_hive_keys",
    "require_hive_parquet_support",
    "supports_hive_parquet",
]
