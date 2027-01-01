from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

FILE_HEADERS_KEY = "csv_file_headers"
_TABLE_WIDE_SETTINGS = (
    "csv_delimiter",
    "csv_quote",
    "csv_encoding",
    "csv_null_marker",
    "csv_normalize_booleans",
)


def merge_entry_metadata(entries: Sequence[Any]) -> dict[str, Any] | None:
    if not entries or not entries[0].metadata:
        return None
    merged = dict(entries[0].metadata)
    headers = {
        Path(entry.path).name: bool(entry.metadata["csv_has_header"])
        for entry in entries
        if "csv_has_header" in (entry.metadata or {})
    }
    if len(set(headers.values())) > 1:
        merged[FILE_HEADERS_KEY] = headers
    return merged


def conflicting_settings(entries: Sequence[Any]) -> list[str]:
    declared = [entry.metadata or {} for entry in entries]
    return [
        key
        for key in _TABLE_WIDE_SETTINGS
        if len({(key in metadata, repr(metadata.get(key))) for metadata in declared}) > 1
    ]


def partition_files_by_header(files: Sequence[Path], metadata: Mapping[str, Any] | None) -> list[list[Path]]:
    headers = (metadata or {}).get(FILE_HEADERS_KEY)
    if not headers:
        return [list(files)]
    groups: list[list[Path]] = []
    previous: bool | None = None
    for file in files:
        flag = headers.get(Path(file).name)
        if not groups or flag != previous:
            groups.append([])
        groups[-1].append(file)
        previous = flag
    return groups


def table_file_headers(data_source: Any | None, table_name: str) -> dict[str, bool]:
    metadata = getattr(data_source, "table_metadata", None) or {}
    return (metadata.get(table_name.lower()) or {}).get(FILE_HEADERS_KEY) or {}
