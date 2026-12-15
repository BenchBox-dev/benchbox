from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, manifest_backend_name
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, get_table_files
from benchbox.utils.dataset_generation import capture_manifests, selected_manifest
from benchbox.utils.table_inventory import TableInventory, table_inventory

_T = TypeVar("_T")


def is_native_tpch_source(manifest: dict[str, Any]) -> bool:
    return (
        manifest.get("benchmark") == "tpch"
        and manifest_backend_name(manifest.get("generator_backend")) == NATIVE_BACKEND_NAME
    )


def raw_source_provenance(manifest: dict[str, Any]) -> dict[str, list[str]]:
    return {
        table: [entry["path"] for entry in get_table_files(manifest, table, "tbl")]
        for table in manifest.get("tables", {})
    }


def raw_source_checksums(manifest: dict[str, Any]) -> dict[str, list[str | None]]:
    checksums = {}
    for table in manifest.get("tables", {}):
        entries = get_table_files(manifest, table, "tbl")
        if any(entry.get("checksum") for entry in entries):
            checksums[table] = [entry.get("checksum") for entry in entries]
    return checksums


class NativeTPCHSourceError(ValueError):
    pass


@dataclass(frozen=True)
class TPCHSource:
    root: Path
    manifest: dict[str, Any]

    @classmethod
    def generate(cls, root: Path, generate: Callable[[], _T], *, native: bool) -> tuple[_T, "TPCHSource | None"]:
        with capture_manifests():
            paths = generate()
            manifest = selected_manifest(root / MANIFEST_FILENAME)
            if native:
                return paths, cls.from_manifest(root, manifest or {})
            return paths, cls(root, manifest) if manifest else None

    @classmethod
    def from_manifest(cls, root: Path, manifest: dict[str, Any]) -> "TPCHSource":
        if not is_native_tpch_source(manifest):
            raise NativeTPCHSourceError(f"Native TPC-H source manifest required at {root}")
        return cls(root, manifest)

    def inventory(self, table: str, *, raw: bool = True) -> TableInventory:
        try:
            return table_inventory(
                self.root, self.manifest, table, requested="tbl" if raw else None, allow_directories=not raw
            )
        except (KeyError, ValueError, OSError) as exc:
            raise NativeTPCHSourceError(f"Invalid native TPC-H source for {table!r} at {self.root}: {exc}") from exc
