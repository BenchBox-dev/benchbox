from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.native_datagen import (
    OPEN_TABLE_FORMATS,
    is_table_location,
    load_benchbox_datagen,
    native_library_options,
    open_table_commit_digest,
)
from benchbox.utils.organized_publication import matches_digest
from benchbox.utils.part_publication import publish_json

TABLE_COMMITS_FILENAME = "_datagen_table_commits.json"
TABLE_CODECS = ("snappy", "gzip", "zstd", "none")
STAGED_FILE = re.compile(r"(?P<table>\w+)/data-[A-Za-z0-9]{24}/part-(?P<ordinal>\d{8})\.parquet", re.ASCII)


class PartSetError(DatagenBackendError):
    pass


class PartUsageError(PartSetError):
    pass


def check_table_request(table_format: str, codec: str, level: int | None = None) -> None:
    if table_format not in OPEN_TABLE_FORMATS:
        raise PartUsageError(f"--datagen-part writes delimited files, delta or iceberg, not {table_format!r}")
    if codec not in TABLE_CODECS:
        raise PartUsageError(f"Unsupported {table_format} codec {codec!r}; choose one of: {', '.join(TABLE_CODECS)}")
    if level is not None:
        raise PartUsageError(f"{table_format} parts take no compression level")


def check_table_types(identity: Mapping[str, Any], tables: Iterable[str]) -> None:
    if identity["table_format"] != "delta":
        return
    import pyarrow as pa

    options = native_library_options(identity["benchmark"], "delta", identity["options"]) or None
    for table in tables:
        stream = load_benchbox_datagen().generate_table(
            identity["benchmark"], table, identity["scale_factor"], options=options
        )
        clocks = [
            field.name for field in pa.RecordBatchReader.from_stream(stream).schema if pa.types.is_time(field.type)
        ]
        if clocks:
            raise PartUsageError(f"Delta Lake cannot store the time-of-day columns {clocks} of {table}; use iceberg")


def check_staged_file(entry: Mapping[str, Any]) -> None:
    match = STAGED_FILE.fullmatch(entry["file"])
    if match is None or match["table"] != entry["table"] or int(match["ordinal"]) != entry["part"]:
        raise PartSetError(f"Invalid table, owner or boundary for {entry['file']}")


def staged_file_is_healthy(output_dir: Path, entry: Mapping[str, Any], *, hash_contents: bool = True) -> bool:
    path = output_dir / entry["file"]
    try:
        text = path.with_name("receipt.json").read_bytes()
        receipt = json.loads(text)
        (recorded,) = receipt["files"]
        fresh = (
            recorded["sha256"] == entry["sha256"]
            and (not hash_contents or recorded["modified_ns"] == path.stat().st_mtime_ns)
            and path.with_name(".receipt-sha256").read_text(encoding="ascii") == hashlib.sha256(text).hexdigest()
            and (output_dir / entry["table"] / ".benchbox-owner")
            .read_text(encoding="utf-8")
            .endswith(f":{receipt['owner']}")
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return fresh and (not hash_contents or matches_digest(path, entry["bytes"], entry["sha256"]))


def stage_table_part(
    output_dir: Path, identity: Mapping[str, Any], expected: Mapping[str, Any], *, split: bool
) -> dict[str, Any]:
    benchmark, table, table_format = identity["benchmark"], expected["table"], identity["table_format"]
    try:
        text = load_benchbox_datagen().stage_table(
            benchmark,
            table,
            identity["scale_factor"],
            output_dir.resolve() / table,
            format=table_format,
            compression=identity["compression"],
            parts=identity["parts"] if split else 1,
            part=expected["part"] if split else None,
            seed=identity["seed"],
            options=native_library_options(benchmark, table_format, identity["options"]) or None,
        )
    except ValueError as exc:
        raise PartUsageError(f"Cannot stage {table} as {table_format}: {exc}") from exc
    receipt = json.loads(text)
    if receipt["count"] != 1:
        raise PartSetError(f"Expected one staged file for part {expected['part']} of {table}")
    (file,) = receipt["files"]
    return {
        **expected,
        "file": f"{table}/{receipt['directory']}/{file['name']}",
        "rows": file["rows"],
        "bytes": file["bytes"],
        "sha256": file["sha256"],
    }


def read_table_commits(output_dir: Path) -> dict[str, dict[str, Any]]:
    path = output_dir / TABLE_COMMITS_FILENAME
    if path.is_symlink():
        raise PartSetError(f"Refusing a symlinked commit record: {path}")
    if not path.exists():
        return {}
    try:
        commits = json.loads(path.read_bytes())
        for table, commit in commits.items():
            version, files, replace = commit["version"], commit["files"], commit["replace"]
            if type(version) is not int or version < 0 or (version == 0) != (replace is None):
                raise ValueError("invalid version")
            for ordinal, file in enumerate(files, 1):
                check_staged_file({"table": table, "part": ordinal, "file": file})
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PartSetError(f"Unreadable commit record {path}: {exc}") from exc
    return commits


def _is_published(root: Path, table_format: str, version: int) -> bool:
    if table_format == "delta":
        return (root / "_delta_log" / f"{version:020}.json").is_file()
    return (root / "metadata" / f"v{version + 1}.metadata.json").is_file()


def _commit(output_dir: Path, table: str, commit: Mapping[str, Any]) -> None:
    try:
        receipts = [
            (output_dir / file).with_name("receipt.json").read_text(encoding="utf-8") for file in commit["files"]
        ]
        result = json.loads(
            load_benchbox_datagen().commit_table(
                output_dir.resolve() / table,
                receipts,
                expected_version=commit["version"] - 1,
                replace=commit["replace"],
            )
        )
    except (OSError, ValueError) as exc:
        raise PartSetError(f"Cannot commit {table}: {exc}") from exc
    if [f"{table}/{file['path']}" for file in result["files"]] != commit["files"]:
        raise PartSetError(f"{table} was committed with files that are not in this part set")


def _finished(output_dir: Path, table: str, table_format: str, last: Mapping[str, Any]) -> bool:
    if _is_published(output_dir / table, table_format, last["version"]):
        return True
    try:
        _commit(output_dir, table, last)
    except PartSetError:
        return False
    return True


def _next_commit(last: Mapping[str, Any], files: list[str], *, finished: bool) -> dict[str, Any]:
    changed = {n for n, (old, new) in enumerate(zip(last["files"], files, strict=True), 1) if old != new}
    if finished:
        return {"version": last["version"] + 1, "files": files, "replace": sorted(changed)}
    replace = None if last["replace"] is None else sorted(changed.union(last["replace"]))
    return {"version": last["version"], "files": files, "replace": replace}


def _files_by_table(entries: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    files: dict[str, list[str]] = {}
    for entry in sorted(entries, key=lambda entry: (entry["table"], entry["part"])):
        files.setdefault(entry["table"], []).append(entry["file"])
    return files


def commit_part_tables(output_dir: Path, table_format: str, entries: Sequence[Mapping[str, Any]]) -> None:
    commits = read_table_commits(output_dir)
    for table, files in _files_by_table(entries).items():
        last = commits.get(table)
        if last is None:
            commit = {"version": 0, "files": files, "replace": None}
        elif last["files"] == files:
            commit = last
        else:
            finished = _finished(output_dir, table, table_format, last)
            if not finished and (output_dir / table / ".benchbox-commits" / str(last["version"])).is_dir():
                raise PartSetError(
                    f"Publishing version {last['version']} of {table} was interrupted, and its staged files have "
                    "changed since. Generate the part set into a fresh directory."
                )
            commit = _next_commit(last, files, finished=finished)
        if commit != last:
            commits[table] = commit
            publish_json(output_dir / TABLE_COMMITS_FILENAME, commits)
        _commit(output_dir, table, commit)


def committed_tables(
    output_dir: Path, table_format: str, entries: Sequence[Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    commits = read_table_commits(output_dir)
    tables = {}
    for table, files in _files_by_table(entries).items():
        digest = open_table_commit_digest(table_format, output_dir / table)
        if commits.get(table, {}).get("files") != files or digest is None:
            raise PartSetError(f"{table} has no commit for the current parts; run --verify-parts")
        if not is_table_location(table_format, output_dir / table):
            raise PartSetError(
                f"{table} was moved or copied after it was committed, and its metadata still points at the original "
                "files. Use the original directory or generate the part set again."
            )
        tables[table] = {"version": commits[table]["version"], "commit_digest": digest}
    return tables
