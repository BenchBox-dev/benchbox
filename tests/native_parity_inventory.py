from collections.abc import Iterable
from pathlib import Path
from typing import Any


def generation_paths(root: Path, manifest: dict[str, Any], fmt: str) -> dict[str, Path]:
    paths = {}
    inventory: set[Path] = set()
    for table, record in manifest["tables"].items():
        formats = record["formats"]
        for entries in formats.values():
            inventory.update(root / entry["path"] for entry in entries)
        (entry,) = formats[fmt]
        relative = Path(entry["path"])
        assert len(relative.parts) == 2 and relative.parts[0].startswith(".benchbox-generation-")
        paths[table] = root / relative
    (generation_dir,) = {path.parent for path in paths.values()}
    assert set(generation_dir.iterdir()) == {path for path in inventory if path.parent == generation_dir}
    return paths


def file_stamps(paths: Iterable[Path]) -> dict[Path, tuple[int, int]]:
    result = {}
    for path in paths:
        stat = path.stat()
        result[path] = stat.st_size, stat.st_mtime_ns
    return result
