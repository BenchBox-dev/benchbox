# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchbox.utils.source_files import is_plain_relative

_FIRST_NUMBER = re.compile(r"(\d+)")


def local_iceberg_location(path: str | Path) -> str:
    local_path = Path(path).resolve()
    uri = local_path.as_uri()
    return str(local_path) if os.name == "nt" or "%" in uri else uri


def local_iceberg_properties(metadata_file: Path) -> dict[str, str]:
    if os.name != "nt" or not str(json.loads(metadata_file.read_bytes()).get("location")).startswith("file:"):
        return {}
    return {"py-io-impl": "pyiceberg.io.fsspec.FsspecFileIO"}


def open_static_iceberg_table(metadata_file: Path) -> Any:
    try:
        from pyiceberg.table import StaticTable
    except ImportError as e:
        raise RuntimeError(
            "Iceberg support requires the 'pyiceberg' package. "
            "Install it with: uv add 'pyiceberg[pyarrow]' --optional table-formats"
        ) from e

    return StaticTable.from_metadata(str(metadata_file), local_iceberg_properties(metadata_file))


def open_iceberg_directory(table_dir: str | Path) -> Any:
    metadata_file = resolve_iceberg_metadata_file(table_dir)
    if metadata_file is None:
        raise FileNotFoundError(f"No Iceberg metadata found under {table_dir}")
    return open_static_iceberg_table(metadata_file)


def is_iceberg_directory(path: str | Path) -> bool:
    path = Path(path)
    metadata = path / "metadata"
    if not path.is_dir() or not metadata.is_dir():
        return False
    return (metadata / "version-hint.text").exists() or bool(list(metadata.glob("*.metadata.json")))


def _metadata_sort_key(metadata_file: Path) -> tuple[int, str]:
    match = _FIRST_NUMBER.search(metadata_file.name)
    return (int(match.group(1)), metadata_file.name) if match else (10**18, metadata_file.name)


def resolve_iceberg_metadata_file(path: str | Path) -> Path | None:
    path = Path(path)
    metadata = path / "metadata"
    if not path.is_dir() or not metadata.is_dir():
        return None
    hint = metadata / "version-hint.text"
    if hint.is_file():
        try:
            version = int(hint.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            version = None
        if version is not None:
            candidate = metadata / f"v{version}.metadata.json"
            if candidate.is_file():
                return candidate
    candidates = sorted(metadata.glob("*.metadata.json"), key=_metadata_sort_key)
    if not candidates:
        return None
    return candidates[-1]


_METADATA_VERSION_RE = re.compile(r"(\d+)-.*\.metadata\.json")


@dataclass
class RelocatedIcebergGraph:
    metadata_location: str
    graph_files: dict[str, Path] = field(default_factory=dict)
    data_files: list[str] = field(default_factory=list)


@dataclass
class IcebergCurrentFiles:
    metadata_file: str
    metadata: Any
    snapshot: Any
    manifest_list: str | None
    manifests: list[tuple[str, Any, list[Any]]]
    data_files: list[str]

    def relative_paths(self) -> list[str]:
        graph = [self.metadata_file, *([self.manifest_list] if self.manifest_list else [])]
        return [*graph, *(relative for relative, _, _ in self.manifests), *self.data_files]


def _contained_file(
    table_path: Path, location: str, recorded: str, kind: str = "file", *, scan_path: Callable[[str], str] | None = None
) -> str:
    relative = recorded[len(location) + 1 :]
    member = Path(relative)
    if not recorded.startswith(f"{location}/") or not is_plain_relative(member) or not (table_path / member).is_file():
        raise ValueError(f"Iceberg table {table_path} refers to a {kind} it does not contain: {recorded}")
    if scan_path is not None:
        local = (table_path / member).resolve()
        if not local.is_relative_to(table_path) or Path(scan_path(recorded)).resolve() != local:
            raise ValueError(f"Iceberg table {table_path} scans a {kind} outside its verified graph: {recorded}")
    return relative


def _local_scan_path(io: Any) -> Callable[[str], str]:
    from pyiceberg.io.pyarrow import PyArrowFileIO

    if type(io) is PyArrowFileIO:

        def parse(location: str) -> str:
            scheme, authority, path = io.parse_location(location, io.properties)
            if scheme != "file" or authority:
                raise ValueError(f"Iceberg scan location is not local: {location}")
            return path

        return parse

    from pyiceberg.io.fsspec import FsspecFileIO

    if type(io) is FsspecFileIO:
        from fsspec.implementations.local import LocalFileSystem

        def parse_fsspec(location: str) -> str:
            if not Path(location).is_absolute() and not location.startswith("file:///"):
                raise ValueError(f"Iceberg scan location is not local: {location}")
            return LocalFileSystem._strip_protocol(location)

        return parse_fsspec
    raise ValueError("Cannot verify local Iceberg scan paths for this FileIO")


def read_iceberg_current_files(table_dir: str | Path, *, require_local_scan: bool = False) -> IcebergCurrentFiles:
    from pyiceberg.io.pyarrow import PyArrowFileIO
    from pyiceberg.manifest import DataFileContent, read_manifest_list
    from pyiceberg.table.metadata import TableMetadataUtil

    table_path = Path(table_dir)
    if require_local_scan:
        table_path = table_path.resolve()
    metadata_file = resolve_iceberg_metadata_file(table_path)
    if metadata_file is None:
        raise ValueError(f"Not an Iceberg table directory: {table_path}")

    if require_local_scan:
        table = open_static_iceberg_table(metadata_file)
        metadata, io = table.metadata, table.io
        scan_path = _local_scan_path(io)
    else:
        metadata = TableMetadataUtil.parse_obj(json.loads(metadata_file.read_text(encoding="utf-8")))
        io = PyArrowFileIO()
        scan_path = None
    location = metadata.location.rstrip("/")
    snapshot = next((s for s in metadata.snapshots if s.snapshot_id == metadata.current_snapshot_id), None)
    manifest_list = None
    manifests: list[tuple[str, Any, list[Any]]] = []
    data_files: set[str] = set()
    if snapshot is not None:
        manifest_list = _contained_file(table_path, location, snapshot.manifest_list, scan_path=scan_path)
        list_location = snapshot.manifest_list if require_local_scan else str(table_path / manifest_list)
        for manifest in read_manifest_list(io.new_input(list_location)):
            relative = _contained_file(table_path, location, manifest.manifest_path, scan_path=scan_path)
            if not require_local_scan:
                manifest[0] = str(table_path / relative)
            entries = manifest.fetch_manifest_entry(io, discard_deleted=True)
            if not entries and not require_local_scan:
                continue
            for entry in entries:
                if entry.data_file.content != DataFileContent.DATA:
                    raise ValueError(f"Iceberg table {table_path} has delete files, which cannot be moved")
                data_files.add(
                    _contained_file(table_path, location, entry.data_file.file_path, "data file", scan_path=scan_path)
                )
            manifests.append((relative, manifest, entries))

    return IcebergCurrentFiles(
        metadata_file=metadata_file.relative_to(table_path).as_posix(),
        metadata=metadata,
        snapshot=snapshot,
        manifest_list=manifest_list,
        manifests=manifests,
        data_files=sorted(data_files),
    )


def relocate_iceberg_table(
    table_dir: str | Path,
    dest_uri: str,
    staging_dir: str | Path,
) -> RelocatedIcebergGraph:
    from pyiceberg.io.pyarrow import PyArrowFileIO
    from pyiceberg.manifest import write_manifest, write_manifest_list
    from pyiceberg.serializers import ToOutputFile

    table_path = Path(table_dir)
    source = read_iceberg_current_files(table_path)
    metadata = source.metadata
    current = source.snapshot

    dest_prefix = dest_uri.rstrip("/")
    location = metadata.location.rstrip("/")
    staging = Path(staging_dir)
    (staging / "metadata").mkdir(parents=True, exist_ok=True)
    io = PyArrowFileIO()
    graph_files: dict[str, Path] = {}
    tag = hashlib.sha256(dest_prefix.encode("utf-8") + (table_path / source.metadata_file).read_bytes()).hexdigest()[
        :32
    ]

    if current is not None:
        specs = {spec.spec_id: spec for spec in metadata.partition_specs}
        relocated_manifests = []
        for index, (_, manifest, entries) in enumerate(source.manifests):
            manifest_rel = f"metadata/reloc-{tag[:16]}-{index}.manifest.avro"
            with write_manifest(
                metadata.format_version,
                specs[manifest.partition_spec_id],
                metadata.schema(),
                io.new_output(str(staging / manifest_rel)),
                current.snapshot_id,
                "null",
            ) as writer:
                for entry in entries:
                    entry.data_file[1] = f"{dest_prefix}{entry.data_file.file_path[len(location) :]}"
                    if entry.status.name == "EXISTING":
                        writer.existing(entry)
                    else:
                        writer.add(entry)
                new_manifest = writer.to_manifest_file()
            new_manifest[0] = f"{dest_prefix}/{manifest_rel}"
            relocated_manifests.append(new_manifest)
            graph_files[manifest_rel] = staging / manifest_rel

        list_rel = f"metadata/reloc-{tag[:16]}.avro"
        with write_manifest_list(
            metadata.format_version,
            io.new_output(str(staging / list_rel)),
            current.snapshot_id,
            current.parent_snapshot_id,
            current.sequence_number,
            "null",
        ) as list_writer:
            list_writer.add_manifests(relocated_manifests)
        graph_files[list_rel] = staging / list_rel
        new_manifest_list = f"{dest_prefix}/{list_rel}"
    else:
        new_manifest_list = None

    existing_versions = [
        int(match.group(1))
        for candidate in (table_path / "metadata").glob("*.metadata.json")
        if (match := _METADATA_VERSION_RE.fullmatch(candidate.name)) is not None
    ]
    next_version = (max(existing_versions) + 1) if existing_versions else 0
    meta_rel = f"metadata/{next_version:05d}-{tag}.metadata.json"
    update: dict[str, Any] = {
        "location": dest_prefix,
        "metadata_log": [],
        "statistics": [],
        "partition_statistics": [],
    }
    if current is not None:
        update["snapshots"] = [current.model_copy(update={"manifest_list": new_manifest_list})]
        update["snapshot_log"] = [entry for entry in metadata.snapshot_log if entry.snapshot_id == current.snapshot_id]
        update["refs"] = {name: ref for name, ref in metadata.refs.items() if ref.snapshot_id == current.snapshot_id}
    metadata = metadata.model_copy(update=update)
    ToOutputFile.table_metadata(metadata, io.new_output(str(staging / meta_rel)))
    graph_files[meta_rel] = staging / meta_rel

    return RelocatedIcebergGraph(
        metadata_location=f"{dest_prefix}/{meta_rel}",
        graph_files=graph_files,
        data_files=source.data_files,
    )
