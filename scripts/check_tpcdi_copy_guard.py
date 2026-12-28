#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import subprocess
import sys
from pathlib import Path

HASH_LIST = "_sources/tpc-di/databricks-tpc-di/FORBIDDEN_HASHES.json"
APPROVED_HASHES = "quality/comment-policy-approved-external-hashes.json"
TPC_DIRS = ("benchbox/_binaries/tpc-di/", "_sources/tpc-di/")
ETL_DIR = "benchbox/core/tpcdi/etl/"
ETL_PROVENANCE = "benchbox/core/tpcdi/etl/PROVENANCE.json"
FORBIDDEN_GROUPS = ("generator_and_tools", "audit_snapshots", "digen_output", "official_tools_archive")
FORBIDDEN_NAMES = frozenset(
    {
        "pdgf.jar",
        "digen.jar",
        "digen.asp",
        "digen_build.zip",
        "tpc-di.jar",
        "tpc-di_src.jar",
        "commons-net-3.3.jar",
        "commons.lang3.time.jar",
        "javassist.jar",
        "log4j-1.2.15.jar",
        "xercesimpl.jar",
        "xml-apis.jar",
        "constants.properties",
        "pseudotextgenerator.properties",
        "log4j.xml",
        "pdgf.log",
    }
)
FORBIDDEN_NAME_PATTERNS = (re.compile(r"tpc-di-.*\.xml"), re.compile(r".*-audit\.xml"))
TOOLS_ZIP_MARKERS = ("tpc-di", "tpcdi", "digen", "pdgf")


def git_output(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout.decode("utf-8")


def scan_tree(root: Path, max_bytes: int) -> tuple[list[str], dict[str, str], list[str]]:
    listed = git_output(root, "ls-files", "-t", "-z", "--stage", "--cached", "--others", "--exclude-standard")
    files = []
    digests = {}
    gitlinks = []
    for entry in listed.split("\0"):
        if not entry:
            continue
        untracked = entry.startswith("? ")
        if untracked:
            name = entry[2:]
        else:
            metadata, name = entry.split("\t", 1)
            if metadata[2:].startswith("160000 "):
                gitlinks.append(name)
                continue

        path = root / name
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                if untracked:
                    continue
                raise OSError(f"tracked path is not a regular file: {name}")
            if info.st_size <= max_bytes:
                digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            if not untracked:
                raise
            continue
        files.append(name)
    return files, digests, gitlinks


def load_forbidden(path: Path) -> tuple[set[str], int]:
    groups = json.loads(path.read_text(encoding="utf-8"))["forbidden_by_content"]
    missing = [group for group in FORBIDDEN_GROUPS if not groups.get(group)]
    if missing:
        raise ValueError(f"the forbidden hash list has no entries for {', '.join(missing)}")
    entries = [entry for group in FORBIDDEN_GROUPS for entry in groups[group]]
    return {entry["sha256"] for entry in entries}, max(entry["bytes"] for entry in entries)


def load_official(path: Path) -> set[str]:
    return {entry["sha256"] for entry in json.loads(path.read_text(encoding="utf-8"))["files"]}


def recorded_hash_violations(digests: dict[str, str], forbidden: set[str]) -> list[str]:
    return [name for name, digest in digests.items() if digest in forbidden]


def official_misplaced_violations(digests: dict[str, str], official: set[str]) -> list[str]:
    return [
        name
        for name, digest in digests.items()
        if digest in official and not any(name.startswith(directory) for directory in TPC_DIRS)
    ]


def misplaced_tool_violations(files: list[str]) -> list[str]:
    found = []
    for name in files:
        base = name.rsplit("/", 1)[-1].lower()
        marked = base.replace("_", "-")
        is_tools_zip = base.endswith(".zip") and any(marker in marked for marker in TOOLS_ZIP_MARKERS)
        is_named = base in FORBIDDEN_NAMES or any(pattern.fullmatch(base) for pattern in FORBIDDEN_NAME_PATTERNS)
        if is_named or base.endswith(".dict") or is_tools_zip:
            found.append(name)
    return found


def listed_etl_sql(root: Path) -> set[str]:
    path = root / ETL_PROVENANCE
    if not path.is_file():
        return set()
    return {entry["path"] for entry in json.loads(path.read_text(encoding="utf-8"))["files"]}


def unlisted_sql_violations(root: Path, files: list[str]) -> list[str]:
    listed = listed_etl_sql(root)
    return [name for name in files if name.startswith(ETL_DIR) and name.endswith(".sql") and name not in listed]


def check(root: Path, hash_list: Path | None = None, approved_hashes: Path | None = None) -> list[str]:
    forbidden, max_bytes = load_forbidden(hash_list or root / HASH_LIST)
    official = load_official(approved_hashes or root / APPROVED_HASHES)
    files, digests, gitlinks = scan_tree(root, max_bytes)
    problems = []
    problems += [f"recorded project file: {n}" for n in recorded_hash_violations(digests, forbidden)]
    problems += [
        f"official archive file outside the TPC directories: {n}"
        for n in official_misplaced_violations(digests, official)
    ]
    problems += [f"generator or tool file: {n}" for n in misplaced_tool_violations(files)]
    problems += [f"ETL SQL not listed in {ETL_PROVENANCE}: {n}" for n in unlisted_sql_violations(root, files)]
    problems += [f"gitlink entry: {n}" for n in gitlinks]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when copied project files or misplaced TPC-DI tool files are in the tree."
    )
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--hash-list", type=Path)
    parser.add_argument("--approved-hashes", type=Path)
    args = parser.parse_args(argv)
    try:
        problems = check(args.root.resolve(), args.hash_list, args.approved_hashes)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"copy guard: cannot run: {error}", file=sys.stderr)
        return 2
    if problems:
        print("\n".join(sorted(problems)), file=sys.stderr)
        print(f"copy guard: {len(problems)} violations", file=sys.stderr)
        return 1
    print("copy guard: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
