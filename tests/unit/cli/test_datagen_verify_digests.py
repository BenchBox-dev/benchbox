from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from benchbox.cli.app import cli
from benchbox.cli.exit_codes import ExitCode
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, write_generated_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _dataset(directory: Path) -> Path:
    table_dir = directory / "lineitem"
    table_dir.mkdir(parents=True)
    (table_dir / "data.parquet").write_bytes(b"organized-rows")
    (directory / "nation.tbl").write_bytes(b"1|FRANCE|\n")
    write_generated_manifest(
        {
            "tables": {
                "lineitem": {"formats": {"delta": [{"path": "lineitem", "size_bytes": 14}]}},
                "nation": {"formats": {"tbl": [{"path": "nation.tbl", "size_bytes": 10}]}},
            }
        },
        directory,
    )
    return directory


def _verify(directory: Path, *extra: str) -> Result:
    return CliRunner().invoke(cli, ["datagen", "--verify-digests", str(directory), *extra])


def _flat(result: Result) -> str:
    return re.sub(r"\s+", " ", result.output)


def _edit_manifest(directory: Path, edit: Any) -> None:
    path = directory / MANIFEST_FILENAME
    manifest = json.loads(path.read_bytes())
    edit(manifest)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def test_verify_digests_accepts_unchanged_files_and_directory_tables(tmp_path: Path) -> None:
    directory = _dataset(tmp_path / "data")
    before = {path: path.stat().st_mtime_ns for path in directory.rglob("*")}
    result = _verify(directory)
    assert result.exit_code == 0, result.output
    assert "Digests verified" in _flat(result)
    assert {path: path.stat().st_mtime_ns for path in directory.rglob("*")} == before


@pytest.mark.parametrize("victim", ["nation.tbl", "lineitem/data.parquet"])
def test_verify_digests_refuses_same_size_corruption(tmp_path: Path, victim: str) -> None:
    directory = _dataset(tmp_path / "data")
    path = directory / victim
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert "changed since generation" in _flat(result)


def test_verify_digests_refuses_a_missing_file(tmp_path: Path) -> None:
    directory = _dataset(tmp_path / "data")
    (directory / "nation.tbl").unlink()
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert "nation.tbl" in _flat(result)


def test_verify_digests_refuses_a_path_outside_the_directory(tmp_path: Path) -> None:
    directory = _dataset(tmp_path / "data")
    (tmp_path / "nation.tbl").write_bytes(b"1|FRANCE|\n")
    _edit_manifest(directory, lambda m: m["tables"]["nation"]["formats"]["tbl"][0].update(path="../nation.tbl"))
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert "not a regular file" in _flat(result)


def test_verify_digests_refuses_an_entry_without_a_stamp(tmp_path: Path) -> None:
    directory = _dataset(tmp_path / "data")
    _edit_manifest(directory, lambda m: m["tables"]["nation"]["formats"]["tbl"][0].pop("sha256"))
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert "no SHA-256 digest" in _flat(result)


@pytest.mark.parametrize("payload", [None, "not json", "[]", '{"tables": []}', '{"tables": {}}'])
def test_verify_digests_refuses_an_unusable_manifest(tmp_path: Path, payload: str | None) -> None:
    if payload is not None:
        (tmp_path / MANIFEST_FILENAME).write_text(payload, encoding="utf-8")
    result = _verify(tmp_path)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert "❌" in result.output


@pytest.mark.parametrize(
    "extra",
    [
        ["--benchmark", "tpch"],
        ["--scale", "1"],
        ["--output", "out"],
        ["--seed", "1"],
        ["--format", "parquet"],
        ["--compression", "zstd"],
        ["--datagen-part", "1/2"],
        ["--timeout", "5"],
        ["--verify-parts", "out"],
    ],
)
def test_verify_digests_rejects_generation_options(tmp_path: Path, extra: list[str]) -> None:
    result = _verify(_dataset(tmp_path / "data"), *extra)
    assert result.exit_code == ExitCode.USAGE, result.output
    assert f"--verify-digests cannot be combined with {extra[0]}" in _flat(result)
