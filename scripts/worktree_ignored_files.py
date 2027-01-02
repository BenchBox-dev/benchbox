from __future__ import annotations

import base64
import csv
import hashlib
import io
import posixpath
import re
import subprocess
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Set

TYPING_ROOT = "quality/sqlglot-typing/"
TYPING_ARCHIVE = "benchbox/_vendor/benchbox_sqlglot-{}-py3-none-any.whl.zip"
TYPING_VERSION = f"{TYPING_ROOT}benchbox/_vendor/sqlglot/_version.py"
TYPING_VERSION_LINE = re.compile(r"^__version__ = '([0-9][0-9a-z.]*)'$", re.MULTILINE)
COPIED_TYPING_FILES = ("benchbox/__init__.py", "benchbox/_vendor/__init__.py")
ENVIRONMENTS = (".venv", "_project/scripts/.venv")

GENERATED = re.compile(
    r"(?:.*/)?(?:__pycache__/[^/]+\.py[co]|\.DS_Store)"
    r"|benchbox\.egg-info/(?:PKG-INFO|SOURCES\.txt|dependency_links\.txt|entry_points\.txt|requires\.txt|top_level\.txt)"
    r"|\.pytest_cache/(?:CACHEDIR\.TAG|README\.md|\.gitignore|v/cache/(?:nodeids|lastfailed|stepwise))"
    r"|\.ruff_cache/(?:CACHEDIR\.TAG|\.gitignore|[0-9.]+/[0-9]+)"
    r"|\.mypy_cache/(?:CACHEDIR\.TAG|\.gitignore|[0-9.]+/(?:cache\.\d+\.db|(?:[^/]+/)*[^/]+\.(?:data|meta)\.json))"
    r"|\.import_linter_cache/(?:CACHEDIR\.TAG|\.gitignore|[0-9a-f]{40}\.data\.json|benchbox\.meta\.json)"
    r"|\.build/(?:CACHEDIR\.TAG|\.buildSystem_debug)"
    r"|\.benchbox-preflight-receipt"
)
ENVIRONMENT_LAYOUT = re.compile(
    r"(?:_project/scripts/)?\.venv/(?:\.gitignore|\.lock|CACHEDIR\.TAG|pyvenv\.cfg|lib64"
    r"|bin/(?:python[0-9.]*|activate[\w.]*|deactivate\.bat|pydoc\.bat)"
    r"|lib/python[0-9.]+/site-packages/_virtualenv\.(?:py|pth))"
)

LAYOUT_LINK = re.compile(r"(?:_project/scripts/)?\.venv/(?:lib64|bin/python[0-9.]*)")


def _matches_environment_layout(root: Path, name: str, primary: Path) -> bool:
    path = root / name
    reference = primary / name
    if primary == root:
        return False
    if path.is_symlink():
        return (
            bool(LAYOUT_LINK.fullmatch(name))
            and reference.is_symlink()
            and path.readlink() == reference.readlink()
            and path.exists()
        )
    if not path.is_file() or LAYOUT_LINK.fullmatch(name):
        return False
    if "/bin/" not in name:
        return True
    if reference.is_symlink() or not reference.is_file():
        return False
    template = reference.read_bytes().replace(bytes(primary), bytes(root))
    return path.read_bytes() == template


def _installed_hashes(root: Path) -> Dict[str, Set[str]]:
    hashes: Dict[str, Set[str]] = defaultdict(set)
    for environment in ENVIRONMENTS:
        for manifest in root.glob(f"{environment}/lib/python*/site-packages/*.dist-info/RECORD"):
            site_packages = manifest.parent.parent.relative_to(root).as_posix()
            with manifest.open(encoding="utf-8", newline="") as rows:
                for row in csv.reader(rows):
                    if len(row) >= 2:
                        hashes[posixpath.normpath(f"{site_packages}/{row[0]}")].add(row[1])
    return hashes


def _matches_manifest(root: Path, name: str, recorded: Set[str]) -> bool:
    if name.endswith(".dist-info/RECORD"):
        return True
    digest = base64.urlsafe_b64encode(hashlib.sha256((root / name).read_bytes()).digest())
    return f"sha256={digest.decode('ascii').rstrip('=')}" in recorded


def _committed_wheel(root: Path, wheel: str) -> Optional[bytes]:
    added = ["git", "log", "-1", "--no-renames", "--diff-filter=A", "--format=%H", "--", wheel]
    commit = subprocess.run(added, cwd=root, capture_output=True, encoding="utf-8").stdout.strip()
    if not commit:
        return None
    blob = subprocess.run(["git", "cat-file", "blob", f"{commit}:{wheel}"], cwd=root, capture_output=True)
    return blob.stdout if blob.returncode == 0 else None


def _was_committed(root: Path, member: str, copy: Path) -> bool:
    blob = subprocess.run(
        ["git", "hash-object", "--no-filters", str(copy)], cwd=root, capture_output=True, encoding="utf-8"
    ).stdout.strip()
    history = ["git", "log", "-1", "-m", "--format=%H", f"--find-object={blob}", "--", member]
    return bool(blob) and bool(subprocess.run(history, cwd=root, capture_output=True, encoding="utf-8").stdout.strip())


def _typing_sources(root: Path) -> Dict[str, Set[bytes]]:
    wheels = [archive.read_bytes() for archive in root.glob(TYPING_ARCHIVE.format("*"))]
    version_file = root / TYPING_VERSION
    copied = TYPING_VERSION_LINE.search(version_file.read_text(encoding="utf-8")) if version_file.is_file() else None
    if copied and not (root / TYPING_ARCHIVE.format(copied[1])).is_file():
        committed = _committed_wheel(root, TYPING_ARCHIVE.format(copied[1]))
        if committed:
            wheels.append(committed)
    sources: Dict[str, Set[bytes]] = defaultdict(set)
    for wheel in wheels:
        with zipfile.ZipFile(io.BytesIO(wheel)) as bundle:
            for member in bundle.namelist():
                sources[TYPING_ROOT + member].add(bundle.read(member))
    for member in COPIED_TYPING_FILES:
        copy = root / TYPING_ROOT / member
        if copy.is_file() and _was_committed(root, member, copy):
            sources[TYPING_ROOT + member] = {copy.read_bytes()}
    return sources


def unrecognised_ignored_file(root: Path, known: FrozenSet[str] = frozenset()) -> Optional[str]:
    listing = subprocess.run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z"], cwd=root, capture_output=True
    )
    if listing.returncode != 0 or listing.stderr:
        raise OSError("git ls-files could not list them")
    names: List[str] = [name for name in listing.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
    installed = _installed_hashes(root)
    typing_sources = _typing_sources(root) if any(name.startswith(TYPING_ROOT) for name in names) else {}
    primary = None
    for name in names:
        path = root / name
        if ENVIRONMENT_LAYOUT.fullmatch(name):
            if primary is None:
                common = subprocess.check_output(
                    ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root, encoding="utf-8"
                )
                primary = Path(common.strip()).parent
            if _matches_environment_layout(root, name, primary):
                continue
            return name
        if not path.is_symlink() and path.is_file():
            if name in known or GENERATED.fullmatch(name):
                continue
            if name in installed and _matches_manifest(root, name, installed[name]):
                continue
            if name in typing_sources and path.read_bytes() in typing_sources[name]:
                continue
        return name
    return None
