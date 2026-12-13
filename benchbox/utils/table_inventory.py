from __future__ import annotations

import stat
from collections.abc import Iterable
from pathlib import Path
from typing import cast


def source_paths(paths: Iterable[Path], *, check_files: bool = True) -> list[Path]:
    files = cast(list[Path], paths) if isinstance(paths, list) else list(paths)
    seen: set[tuple[int, int] | Path] = set()
    for path in files:
        try:
            info = path.stat()
        except FileNotFoundError:
            if check_files:
                raise ValueError(f"Manifest source is not a file: {path}") from None
            identity = path.resolve()
        else:
            if check_files and not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Manifest source is not a file: {path}")
            identity = (info.st_dev, info.st_ino) if info.st_ino else path.resolve()
        if identity in seen:
            raise ValueError(f"Manifest lists duplicate source file {path}")
        seen.add(identity)
    return files
