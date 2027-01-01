from __future__ import annotations

import csv
import posixpath
import re
import subprocess
import zipfile
from pathlib import Path
from typing import List, Optional, Set

TYPING_ROOT = "quality/sqlglot-typing/"
TYPING_ARCHIVES = "benchbox/_vendor/benchbox_sqlglot-*.whl.zip"
COPIED_TYPING_FILES = ("benchbox/__init__.py", "benchbox/_vendor/__init__.py")
ENVIRONMENT_MANIFESTS = ".venv/lib/python*/site-packages/*.dist-info/RECORD"

GENERATED = re.compile(
    r"(?:.*/)?(?:__pycache__/[^/]+\.py[co]|\.DS_Store)"
    r"|benchbox\.egg-info/(?:PKG-INFO|SOURCES\.txt|dependency_links\.txt|entry_points\.txt|requires\.txt|top_level\.txt)"
    r"|\.pytest_cache/(?:CACHEDIR\.TAG|README\.md|\.gitignore|v/cache/(?:nodeids|lastfailed|stepwise))"
    r"|\.ruff_cache/(?:CACHEDIR\.TAG|\.gitignore|[0-9.]+/[0-9]+)"
    r"|\.mypy_cache/(?:CACHEDIR\.TAG|\.gitignore|[0-9.]+/(?:cache\.\d+\.db|(?:[^/]+/)*[^/]+\.(?:data|meta)\.json))"
    r"|\.import_linter_cache/(?:CACHEDIR\.TAG|\.gitignore|[0-9a-f]{40}\.data\.json|[\w.]+\.meta\.json)"
    r"|\.build/(?:CACHEDIR\.TAG|\.buildSystem_debug)"
    r"|\.benchbox-preflight-receipt"
)
ENVIRONMENT_LAYOUT = re.compile(
    r"\.venv/(?:\.gitignore|\.lock|CACHEDIR\.TAG|pyvenv\.cfg|lib64"
    r"|bin/(?:python[0-9.]*|activate[\w.]*|deactivate\.bat|pydoc\.bat)"
    r"|lib/python[0-9.]+/site-packages/_virtualenv\.(?:py|pth))"
)


def _installed_files(root: Path) -> Set[str]:
    installed: Set[str] = set()
    for manifest in root.glob(ENVIRONMENT_MANIFESTS):
        site_packages = manifest.parent.parent.relative_to(root).as_posix()
        with manifest.open(encoding="utf-8", newline="") as rows:
            installed.update(posixpath.normpath(f"{site_packages}/{row[0]}") for row in csv.reader(rows) if row)
    return installed


def _matches_typing_source(root: Path, name: str) -> bool:
    member = name.removeprefix(TYPING_ROOT)
    content = (root / name).read_bytes()
    if member in COPIED_TYPING_FILES:
        return content == (root / member).read_bytes()
    for archive in root.glob(TYPING_ARCHIVES):
        with zipfile.ZipFile(archive) as bundle:
            if member in bundle.namelist() and bundle.read(member) == content:
                return True
    return False


def unrecognised_ignored_file(root: Path) -> Optional[str]:
    listing = subprocess.run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z"], cwd=root, capture_output=True
    )
    if listing.returncode != 0 or listing.stderr:
        return "unreadable ignored-file listing"
    names: List[str] = [name for name in listing.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
    installed = _installed_files(root)
    for name in names:
        if name in installed or ENVIRONMENT_LAYOUT.fullmatch(name):
            continue
        if not (root / name).is_symlink() and (root / name).is_file():
            if GENERATED.fullmatch(name):
                continue
            if name.startswith(TYPING_ROOT) and _matches_typing_source(root, name):
                continue
        return name
    return None
