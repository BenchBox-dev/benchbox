from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.commands import COMMANDS
from benchbox.cli.commands.part_replace import replace_part_set
from benchbox.core import part_replace
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def accept_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        part_replace, "verify_part_set", lambda directory, *, locked=False: directory / MANIFEST_FILENAME
    )


def _make_set(parent: Path, name: str, payload: str) -> Path:
    directory = parent / name
    directory.mkdir()
    (directory / MANIFEST_FILENAME).write_text(payload, encoding="utf-8")
    return directory


def test_command_is_registered() -> None:
    assert "replace-part-set" in {command.name for command in COMMANDS}


def test_cli_replaces_then_reports_backup(tmp_path: Path) -> None:
    old = _make_set(tmp_path, "tpch", "old")
    new = _make_set(tmp_path, "tpch_new", "new")

    result = CliRunner().invoke(
        replace_part_set,
        [
            str(old),
            "--with",
            str(new),
            "--expect-manifest-sha256",
            file_sha256(old / MANIFEST_FILENAME),
            "--readers-stopped",
        ],
    )

    assert result.exit_code == 0, result.output
    assert (old / MANIFEST_FILENAME).read_text(encoding="utf-8") == "new"
    assert len(list(tmp_path.glob("tpch.replaced-*"))) == 1


def test_cli_reports_refusal_without_changing_sets(tmp_path: Path) -> None:
    old = _make_set(tmp_path, "tpch", "old")
    new = _make_set(tmp_path, "tpch_new", "new")

    result = CliRunner().invoke(replace_part_set, [str(old), "--with", str(new), "--expect-manifest-sha256", "0" * 64])

    assert result.exit_code != 0
    assert "reader" in result.output
    assert (old / MANIFEST_FILENAME).read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize(
    "arguments",
    [
        ["--with", "x"],
        ["--expect-manifest-sha256", "a" * 64],
        ["--recover", "complete", "--with", "x"],
        ["--recover", "rollback", "--expect-manifest-sha256", "a" * 64],
    ],
)
def test_cli_rejects_mixed_modes(tmp_path: Path, arguments: list[str]) -> None:
    result = CliRunner().invoke(replace_part_set, [str(tmp_path / "tpch"), *arguments, "--readers-stopped"])

    assert result.exit_code == 2
