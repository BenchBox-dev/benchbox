from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from benchbox.utils.datagen_manifest import file_sha256
from benchbox.utils.organized_publication import verify_dataset_digests

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _write(root: Path, contents: dict[str, str]) -> list[Path]:
    paths = []
    for name, text in contents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        paths.append(path)
    return paths


def _converted_table(root: Path, table_format: str, members: dict[str, str]) -> tuple[Path, list[Path]]:
    directory = root / "orders"
    paths = _write(directory, members)
    digests = {name: file_sha256(path) for name, path in zip(members, paths, strict=True)}
    receipt = f".benchbox-{table_format}.json"
    paths += _write(directory, {receipt: json.dumps({"table": "orders", "files": digests})})
    return directory, paths


def _count_reads(monkeypatch: pytest.MonkeyPatch, root: Path, paths: list[Path]) -> Counter[str]:
    names = {(path.stat().st_ino, path.stat().st_mtime_ns): path.relative_to(root).as_posix() for path in paths}
    reads: Counter[str] = Counter()
    original = Path.open

    def counting(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = original(path, mode, *args, **kwargs)
        if "r" in mode:
            info = os.fstat(stream.fileno())
            if name := names.get((info.st_ino, info.st_mtime_ns)):
                reads[name] += 1
        return stream

    monkeypatch.setattr(Path, "open", counting)
    return reads


def _delta_manifest(directory: Path, paths: list[Path]) -> dict[str, Any]:
    entry = {
        "path": directory.name,
        "is_directory": True,
        "size_bytes": sum(path.stat().st_size for path in paths),
        "metadata": {"directory_files": [path.relative_to(directory).as_posix() for path in paths]},
    }
    return {"tables": {"orders": [entry]}}


def test_verifying_an_open_table_reads_each_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory, paths = _converted_table(tmp_path, "delta", {"part-0.parquet": "rows", "_delta_log/0.json": "{}"})
    manifest = _delta_manifest(directory, paths)
    reads = _count_reads(monkeypatch, directory, paths[:-1])

    verify_dataset_digests(manifest, tmp_path)

    assert reads == {"part-0.parquet": 1, "_delta_log/0.json": 1}


def test_a_control_file_matching_only_its_previous_digest_fails_verification(tmp_path: Path) -> None:
    directory, paths = _converted_table(tmp_path, "delta", {"part-0.parquet": "rows", "_delta_log/0.json": "{}"})
    receipt = paths[-1]
    document = json.loads(receipt.read_bytes())
    document["previous"] = {"_delta_log/0.json": document["files"]["_delta_log/0.json"]}
    document["files"]["_delta_log/0.json"] = "0" * 64
    receipt.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="Files changed since generation"):
        verify_dataset_digests(_delta_manifest(directory, paths), tmp_path)
