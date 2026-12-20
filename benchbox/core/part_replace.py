from __future__ import annotations

import json
import os
import re
import secrets
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from benchbox.core.native_parts import PartSetError, verify_part_set
from benchbox.core.part_publication import publication_lock
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256

JOURNAL_VERSION = 1
JOURNAL_GLOB = ".*.part-replace.json"
ATTEMPT_GLOB = ".part-attempt-*"
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

RecoverAction = Literal["complete", "rollback"]
Identity = tuple[int, int]

_STEP_NAMES = ("current-to-backup", "replacement-to-current")


@dataclass(frozen=True)
class ReplaceResult:
    current: Path
    backup: Path | None
    outcome: Literal["replaced", "rolled-back"]


@dataclass(frozen=True)
class _Plan:
    parent: Path
    current: str
    replacement: str
    backup: str
    current_identity: Identity
    replacement_identity: Identity
    old_manifest_sha256: str
    new_manifest_sha256: str

    @property
    def names(self) -> tuple[str, str, str]:
        return (self.current, self.replacement, self.backup)

    def path(self, name: str) -> Path:
        return self.parent / name

    def steps(self) -> tuple[tuple[Path, Path], ...]:
        current, replacement, backup = (self.path(name) for name in self.names)
        return ((current, backup), (replacement, current))

    def journal(self) -> Path:
        return _journal_path(self.parent, self.current)


def _checkpoint(boundary: str) -> None:
    return None


def _journal_path(parent: Path, current_name: str) -> Path:
    return parent / f".{current_name}.part-replace.json"


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _fsync_dir(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _normalize(path: Path) -> Path:
    absolute = Path(os.path.abspath(path))
    if absolute.name in ("", ".", ".."):
        raise PartSetError(f"Unsafe part set path: {path}")
    return absolute.parent.resolve() / absolute.name


def _identity(path: Path) -> Identity | None:
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return None
    return (status.st_dev, status.st_ino)


def _directory_identity(path: Path) -> Identity:
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        raise PartSetError(f"Part set directory does not exist: {path}") from None
    if not stat.S_ISDIR(status.st_mode):
        raise PartSetError(f"Part set must be a real directory, not a symlink or file: {path}")
    return (status.st_dev, status.st_ino)


def _siblings(current: Path, replacement: Path) -> tuple[Path, Path]:
    current, replacement = _normalize(current), _normalize(replacement)
    if current.parent != replacement.parent:
        raise PartSetError(f"Replacement must be a sibling of {current}; got {replacement}")
    if _name_key(current.name) == _name_key(replacement.name):
        raise PartSetError(f"Current and replacement name the same directory: {current}, {replacement}")
    return current, replacement


def _reject_links(root: Path) -> None:
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise PartSetError(f"Refusing a symlink inside a part set: {entry.path}")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))


def _reject_attempts(root: Path) -> None:
    attempts = sorted(root.glob(ATTEMPT_GLOB))
    if attempts:
        raise PartSetError(f"Part staging is in progress in {root}: {attempts[0].name}")


def _manifest_sha256(root: Path) -> str:
    manifest = root / MANIFEST_FILENAME
    if not manifest.is_file():
        raise PartSetError(f"{root} has no {MANIFEST_FILENAME}; verify the part set first")
    return file_sha256(manifest)


def _lock_order(current: Path, replacement: Path) -> list[Path]:
    return sorted((current, replacement), key=os.fspath)


@contextmanager
def _locked(current: Path, replacement: Path) -> Iterator[None]:
    with ExitStack() as stack:
        for path in _lock_order(current, replacement):
            stack.enter_context(publication_lock(path))
        yield


def _pending_journal_names(parent: Path) -> set[str]:
    names: set[str] = set()
    for journal in parent.glob(JOURNAL_GLOB):
        try:
            recorded = json.loads(journal.read_text(encoding="utf-8"))
            names.update((recorded["current"], recorded["replacement"], recorded["backup"]))
        except (OSError, ValueError, KeyError, TypeError):
            raise PartSetError(f"Unreadable part replacement journal; resolve it first: {journal}") from None
    return names


def _refuse_pending(current: Path, replacement: Path) -> None:
    if _pending_journal_names(current.parent) & {current.name, replacement.name}:
        raise PartSetError(f"An interrupted replacement involves {current} or {replacement}; run --recover first")


def _backup_name(parent: Path, current: Path, replacement: Path) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"{current.name}.replaced-{stamp}-{secrets.token_hex(4)}"
    with os.scandir(parent) as entries:
        taken = {_name_key(entry.name) for entry in entries}
    if _name_key(name) in taken or _name_key(name) in {_name_key(current.name), _name_key(replacement.name)}:
        raise PartSetError(f"Backup name {name} already exists in {parent}")
    return name


def _write_journal(plan: _Plan) -> None:
    journal = plan.journal()
    temporary = journal.with_name(f".{journal.name}.{secrets.token_hex(4)}.tmp")
    payload = {"version": JOURNAL_VERSION, **asdict(plan), "parent": str(plan.parent)}
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, journal)
    except FileExistsError:
        raise PartSetError(f"A part replacement is already journaled: {journal}") from None
    finally:
        temporary.unlink(missing_ok=True)
    _fsync_dir(plan.parent)


def _read_journal(journal: Path) -> _Plan:
    try:
        recorded = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PartSetError(f"No interrupted part replacement is journaled at {journal}") from None
    except (OSError, ValueError) as exc:
        raise PartSetError(f"Unreadable part replacement journal {journal}: {exc}") from None
    try:
        if recorded["version"] != JOURNAL_VERSION:
            raise PartSetError(f"Unsupported part replacement journal version in {journal}")
        plan = _Plan(
            parent=Path(recorded["parent"]),
            current=recorded["current"],
            replacement=recorded["replacement"],
            backup=recorded["backup"],
            current_identity=tuple(recorded["current_identity"]),
            replacement_identity=tuple(recorded["replacement_identity"]),
            old_manifest_sha256=recorded["old_manifest_sha256"],
            new_manifest_sha256=recorded["new_manifest_sha256"],
        )
    except (KeyError, TypeError) as exc:
        raise PartSetError(f"Malformed part replacement journal {journal}: {exc!r}") from None
    if any(Path(name).name != name or name in ("", ".", "..") for name in plan.names):
        raise PartSetError(f"Unsafe names in part replacement journal {journal}")
    if not (SHA256_PATTERN.fullmatch(plan.old_manifest_sha256) and SHA256_PATTERN.fullmatch(plan.new_manifest_sha256)):
        raise PartSetError(f"Malformed digests in part replacement journal {journal}")
    return plan


def _state(plan: _Plan) -> int:
    current, replacement, backup = (_identity(plan.path(name)) for name in plan.names)
    original, incoming = plan.current_identity, plan.replacement_identity
    if (current, replacement, backup) == (original, incoming, None):
        return 0
    if (current, replacement, backup) == (None, incoming, original):
        return 1
    if (current, replacement, backup) == (incoming, None, original):
        return 2
    raise PartSetError(
        f"Directories under {plan.parent} do not match journal {plan.journal().name}; nothing was changed. "
        "Inspect the current, replacement and backup directories by hand."
    )


def _move(source: Path, destination: Path, boundary: str) -> None:
    _checkpoint(f"before:{boundary}")
    if os.path.lexists(destination):
        raise PartSetError(f"Refusing to overwrite {destination}")
    os.rename(source, destination)
    _fsync_dir(destination.parent)
    _checkpoint(f"after:{boundary}")


def _advance(plan: _Plan, state: int, target: int) -> None:
    steps = plan.steps()
    for index in range(state, target):
        _move(*steps[index], _STEP_NAMES[index])
    for index in reversed(range(target, state)):
        source, destination = steps[index]
        _move(destination, source, f"undo-{_STEP_NAMES[index]}")


def _finish(plan: _Plan) -> None:
    _checkpoint("before:journal-clear")
    plan.journal().unlink()
    _fsync_dir(plan.parent)


def _original_directory(plan: _Plan, state: int) -> Path:
    return plan.path(plan.current if state == 0 else plan.backup)


def _require_original_intact(plan: _Plan, state: int) -> None:
    original = _original_directory(plan, state)
    if _manifest_sha256(original) != plan.old_manifest_sha256:
        raise PartSetError(
            f"The original part set {original} no longer matches its recorded manifest; nothing was changed"
        )


def replace_part_set(
    current: Path,
    replacement: Path,
    *,
    expected_manifest_sha256: str,
    readers_stopped: bool,
) -> ReplaceResult:
    if not readers_stopped:
        raise PartSetError("Replacing a part set requires confirming every reader of it is stopped")
    expected = expected_manifest_sha256.lower()
    if not SHA256_PATTERN.fullmatch(expected):
        raise PartSetError("The expected manifest SHA-256 must be 64 hexadecimal characters")
    current, replacement = _siblings(current, replacement)
    _refuse_pending(current, replacement)
    identities = (_directory_identity(current), _directory_identity(replacement))
    with _locked(current, replacement):
        if (_directory_identity(current), _directory_identity(replacement)) != identities:
            raise PartSetError("A part set changed while taking its publication lock; retry")
        _refuse_pending(current, replacement)
        for root in (current, replacement):
            _reject_links(root)
            _reject_attempts(root)
        if _manifest_sha256(current) != expected:
            raise PartSetError(f"{current} manifest SHA-256 does not match the expected value; nothing was changed")
        verify_part_set(current, locked=True)
        verify_part_set(replacement, locked=True)
        if _manifest_sha256(current) != expected:
            raise PartSetError(f"{current} manifest changed during verification; nothing was changed")
        plan = _Plan(
            parent=current.parent,
            current=current.name,
            replacement=replacement.name,
            backup=_backup_name(current.parent, current, replacement),
            current_identity=identities[0],
            replacement_identity=identities[1],
            old_manifest_sha256=expected,
            new_manifest_sha256=_manifest_sha256(replacement),
        )
        _write_journal(plan)
        _checkpoint("after:journal")
        _advance(plan, 0, 2)
        _finish(plan)
    return ReplaceResult(current, plan.path(plan.backup), "replaced")


def recover_part_replace(current: Path, action: RecoverAction, *, readers_stopped: bool) -> ReplaceResult:
    if not readers_stopped:
        raise PartSetError("Recovering a part set replacement requires confirming every reader is stopped")
    current = _normalize(current)
    plan = _read_journal(_journal_path(current.parent, current.name))
    replacement = plan.path(plan.replacement)
    with _locked(current, replacement):
        plan = _read_journal(plan.journal())
        if plan.parent != current.parent or plan.current != current.name:
            raise PartSetError(f"Journal does not belong to {current}")
        state = _state(plan)
        _require_original_intact(plan, state)
        for root in (plan.path(name) for name in (plan.current, plan.replacement) if _identity(plan.path(name))):
            _reject_links(root)
            _reject_attempts(root)
        if action == "rollback":
            _advance(plan, state, 0)
            _finish(plan)
            return ReplaceResult(current, None, "rolled-back")
        incoming = replacement if state < 2 else current
        if _manifest_sha256(incoming) != plan.new_manifest_sha256:
            raise PartSetError(f"{incoming} no longer matches the verified replacement manifest; nothing was changed")
        if state < 2:
            verify_part_set(incoming, locked=True)
            if _manifest_sha256(incoming) != plan.new_manifest_sha256:
                raise PartSetError(f"{incoming} manifest changed during verification; nothing was changed")
        _advance(plan, state, 2)
        _finish(plan)
        return ReplaceResult(current, plan.path(plan.backup), "replaced")
