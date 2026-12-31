from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from benchbox.utils.iceberg_layout import read_iceberg_current_files
from benchbox.utils.source_files import is_plain_relative


def _delta_root(table_dir: str | Path) -> str:
    root = os.path.realpath(table_dir)
    if unquote(root) != root:
        raise ValueError(f"Delta table {table_dir} has percent escapes in its path, which deltalake would decode")
    return root


def delta_row_count(table_dir: str | Path) -> int:
    from deltalake import DeltaTable

    return DeltaTable(_delta_root(table_dir)).to_pyarrow_dataset().count_rows()


def live_table_files(table_dir: Path, file_format: str, *, require_local_scan: bool = False) -> list[tuple[Path, str]]:
    _refuse_escaping_links(table_dir)
    if file_format == "delta":
        relative_paths = _delta_files(table_dir)
    else:
        relative_paths = read_iceberg_current_files(table_dir, require_local_scan=require_local_scan).relative_paths()
    return [(table_dir / relative, relative) for relative in relative_paths]


def _refuse_escaping_links(table_dir: Path) -> None:
    root = Path(os.path.realpath(table_dir))
    escaping = sorted(
        path
        for parent, directories, files in os.walk(table_dir)
        for name in (*directories, *files)
        if os.path.islink(path := os.path.join(parent, name)) and not Path(os.path.realpath(path)).is_relative_to(root)
    )
    if escaping:
        raise ValueError(f"Table folder {table_dir} holds links that leave it: {', '.join(escaping[:5])}")


def _delta_files(table_dir: Path) -> list[str]:
    from deltalake import DeltaTable

    table = DeltaTable(_delta_root(table_dir))
    if "deletionVectors" in (table.protocol().reader_features or []):
        raise ValueError(f"Delta table {table_dir} uses deletion vectors, which BenchBox cannot upload")
    root_path = urlsplit(table.table_uri).path
    data_files = []
    for uri in table.file_uris():
        rooted = f"/{uri.lstrip('/')}"
        relative = rooted.removeprefix(root_path)
        member = Path(relative)
        if relative == rooted or not is_plain_relative(member) or not (table_dir / member).is_file():
            raise ValueError(f"Delta table {table_dir} refers to a data file it does not contain: {uri}")
        data_files.append(member.as_posix())
    commits = [f"_delta_log/{version:020d}.json" for version in range(table.version() + 1)]
    for commit in commits:
        if not (table_dir / commit).is_file():
            raise ValueError(f"Delta table {table_dir} needs a complete log for upload; missing {commit}")
    return sorted(data_files) + commits
