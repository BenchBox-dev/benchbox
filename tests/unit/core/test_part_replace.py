from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core import part_replace
from benchbox.core.native_parts import PartSetError
from benchbox.core.part_replace import recover_part_replace, replace_part_set
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256
from benchbox.utils.part_publication import publication_lock

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BOUNDARIES = ("before-first-rename", "before-second-rename", "before-journal-clear")


def _make_set(parent: Path, name: str, payload: str) -> Path:
    directory = parent / name
    directory.mkdir()
    (directory / "data.tbl").write_text(payload, encoding="utf-8")
    (directory / MANIFEST_FILENAME).write_text(f'{{"payload": "{payload}"}}', encoding="utf-8")
    return directory


def _payload(directory: Path) -> str:
    return (directory / "data.tbl").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def fake_verifier(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    verified: list[Path] = []

    def verify(directory: Path, *, locked: bool = False) -> Path:
        assert locked
        manifest = directory / MANIFEST_FILENAME
        if not manifest.is_file():
            raise PartSetError(f"{directory} failed verification")
        verified.append(directory)
        return manifest

    monkeypatch.setattr(part_replace, "verify_part_set", verify)
    return verified


@pytest.fixture
def sets(tmp_path: Path) -> tuple[Path, Path, str]:
    old = _make_set(tmp_path, "tpch", "old")
    new = _make_set(tmp_path, "tpch_new", "new")
    return old, new, file_sha256(old / MANIFEST_FILENAME)


def _replace(old: Path, new: Path, sha: str, **overrides):
    arguments = {"expected_manifest_sha256": sha, "readers_stopped": True, **overrides}
    return replace_part_set(old, new, **arguments)


def _interrupt_at(old: Path, new: Path, sha: str, monkeypatch, boundary: str) -> None:
    move = part_replace._move

    def interrupt_move(source, destination):
        if source == (old if boundary == "before-first-rename" else new):
            raise OSError(boundary)
        move(source, destination)

    def interrupt_finish(plan):
        raise OSError(boundary)

    with monkeypatch.context() as patch:
        if boundary == "before-journal-clear":
            patch.setattr(part_replace, "_finish", interrupt_finish)
        else:
            patch.setattr(part_replace, "_move", interrupt_move)
        with pytest.raises(OSError, match=boundary):
            _replace(old, new, sha)


def _backups(parent: Path) -> list[Path]:
    return sorted(parent.glob("tpch.replaced-*"))


def _journals(parent: Path) -> list[Path]:
    return sorted(parent.glob(".*.part-replace.json"))


def test_replace_swaps_sets_and_keeps_verified_backup(sets, fake_verifier) -> None:
    old, new, sha = sets

    result = _replace(old, new, sha)

    assert _payload(old) == "new"
    assert result.backup is not None and _payload(result.backup) == "old"
    assert result.backup.parent == old.parent
    assert not new.exists()
    assert not _journals(old.parent)
    assert set(fake_verifier) == {old.resolve(), new.resolve()}


def test_replace_refuses_without_reader_confirmation_or_with_wrong_digest(sets) -> None:
    old, new, sha = sets

    with pytest.raises(PartSetError, match="reader"):
        _replace(old, new, sha, readers_stopped=False)
    with pytest.raises(PartSetError, match="does not match"):
        _replace(old, new, "0" * 64)
    with pytest.raises(PartSetError, match="64 hexadecimal"):
        _replace(old, new, "abc")

    assert (_payload(old), _payload(new)) == ("old", "new")
    assert not _backups(old.parent) and not _journals(old.parent)


def test_replace_refuses_unverifiable_replacement_without_changes(sets) -> None:
    old, new, sha = sets
    (new / MANIFEST_FILENAME).unlink()

    with pytest.raises(PartSetError):
        _replace(old, new, sha)

    assert _payload(old) == "old" and new.is_dir()
    assert not _backups(old.parent) and not _journals(old.parent)


def test_replace_refuses_non_sibling_and_aliased_paths(sets, tmp_path: Path) -> None:
    old, new, sha = sets
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    foreign = _make_set(elsewhere, "tpch_new", "new")

    with pytest.raises(PartSetError, match="sibling"):
        _replace(old, foreign, sha)
    with pytest.raises(PartSetError, match="same directory"):
        _replace(old, tmp_path / "TPCH", sha)
    with pytest.raises(PartSetError, match="Unsafe"):
        _replace(old, Path("/"), sha)


def test_replace_refuses_symlinked_set_and_symlink_inside_set(sets, tmp_path: Path) -> None:
    old, new, sha = sets
    link = tmp_path / "tpch_link"
    link.symlink_to(new, target_is_directory=True)

    with pytest.raises(PartSetError, match="real directory"):
        _replace(old, link, sha)

    (new / "escape.tbl").symlink_to(old / "data.tbl")
    with pytest.raises(PartSetError, match="symlink inside"):
        _replace(old, new, sha)
    assert (_payload(old), _payload(new)) == ("old", "new")


@pytest.mark.parametrize("which", ["current", "replacement"])
def test_replace_refuses_active_staging(sets, which: str) -> None:
    old, new, sha = sets
    (old if which == "current" else new).joinpath(".part-attempt-node1").mkdir()

    with pytest.raises(PartSetError, match="staging"):
        _replace(old, new, sha)

    assert _payload(old) == "old" and new.is_dir() and not _backups(old.parent)


def test_replace_refuses_while_publication_lock_is_held(sets) -> None:
    old, new, sha = sets

    with publication_lock(new), pytest.raises(DatagenBackendError, match="in progress"):
        _replace(old, new, sha)

    assert _payload(old) == "old" and new.is_dir() and not _journals(old.parent)


def test_replace_refuses_when_manifest_changes_during_verification(sets, monkeypatch) -> None:
    old, new, sha = sets

    def rewrite(directory: Path, *, locked: bool = False) -> Path:
        (old / MANIFEST_FILENAME).write_text("rewritten", encoding="utf-8")
        return directory / MANIFEST_FILENAME

    monkeypatch.setattr(part_replace, "verify_part_set", rewrite)

    with pytest.raises(PartSetError, match="changed during verification"):
        _replace(old, new, sha)
    assert new.is_dir() and not _journals(old.parent)


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_interruption_preserves_both_sets_and_blocks_new_replacement(sets, monkeypatch, boundary: str) -> None:
    old, new, sha = sets

    _interrupt_at(old, new, sha, monkeypatch, boundary)

    payloads = sorted(_payload(path) for path in old.parent.iterdir() if path.is_dir())
    assert payloads == ["new", "old"]
    assert len(_journals(old.parent)) == 1
    with pytest.raises(PartSetError, match="--recover"):
        _replace(old, new, sha)


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_recover_complete_finishes_interrupted_replacement(sets, monkeypatch, boundary: str) -> None:
    old, new, sha = sets
    _interrupt_at(old, new, sha, monkeypatch, boundary)

    result = recover_part_replace(old, "complete", readers_stopped=True)

    assert result.outcome == "replaced"
    assert _payload(old) == "new"
    assert result.backup is not None and _payload(result.backup) == "old"
    assert not new.exists() and not _journals(old.parent)


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_recover_rollback_restores_original_layout(sets, monkeypatch, boundary: str) -> None:
    old, new, sha = sets
    _interrupt_at(old, new, sha, monkeypatch, boundary)

    result = recover_part_replace(old, "rollback", readers_stopped=True)

    assert result.outcome == "rolled-back"
    assert (_payload(old), _payload(new)) == ("old", "new")
    assert not _backups(old.parent) and not _journals(old.parent)


def test_recover_refuses_without_journal_or_reader_confirmation(sets) -> None:
    old, _, _ = sets

    with pytest.raises(PartSetError, match="reader"):
        recover_part_replace(old, "complete", readers_stopped=False)
    with pytest.raises(PartSetError, match="No interrupted"):
        recover_part_replace(old, "complete", readers_stopped=True)


def _interrupt_after_current_moved(old: Path, new: Path, sha: str, monkeypatch) -> Path:
    _interrupt_at(old, new, sha, monkeypatch, "before-second-rename")
    return _backups(old.parent)[0]


def test_recover_refuses_when_backup_was_modified(sets, monkeypatch) -> None:
    old, new, sha = sets
    backup = _interrupt_after_current_moved(old, new, sha, monkeypatch)
    (backup / MANIFEST_FILENAME).write_text("tampered", encoding="utf-8")

    for action in ("complete", "rollback"):
        with pytest.raises(PartSetError, match="no longer matches"):
            recover_part_replace(old, action, readers_stopped=True)

    assert not old.exists() and new.is_dir() and backup.is_dir()


def test_recover_refuses_when_replacement_changed_after_verification(sets, monkeypatch) -> None:
    old, new, sha = sets
    backup = _interrupt_after_current_moved(old, new, sha, monkeypatch)
    (new / MANIFEST_FILENAME).write_text("swapped", encoding="utf-8")

    with pytest.raises(PartSetError, match="verified replacement manifest"):
        recover_part_replace(old, "complete", readers_stopped=True)

    assert not old.exists() and new.is_dir() and backup.is_dir()


def test_recover_refuses_unexpected_directory_layout(sets, monkeypatch) -> None:
    old, new, sha = sets
    backup = _interrupt_after_current_moved(old, new, sha, monkeypatch)
    _make_set(old.parent, "tpch", "intruder")

    with pytest.raises(PartSetError, match="do not match journal"):
        recover_part_replace(old, "complete", readers_stopped=True)

    assert _payload(old) == "intruder" and _payload(backup) == "old" and _payload(new) == "new"
