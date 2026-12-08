#!/usr/bin/env python3

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

BUNDLE_PREFIX = "results-data/bundles/"
INVENTORY_PATH = "results-data/corpus-inventory.json"
CORPUS_ROOTS = ("results-data/bundles", "results-data/corpus", "results-data/corpus-inventory.json")
REGULAR_MODE = "100644"
_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DELETED = "D"


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    oid: str
    path: str


def _git(*args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], input=stdin, capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout


def require_sha(label: str, value: str) -> str:
    if not _SHA.fullmatch(value):
        raise ValueError(f"{label} is not a full lowercase commit SHA: {value!r}")
    return value


def changed_paths(base_sha: str, merge_sha: str) -> list[tuple[str, str]]:
    require_sha("base", base_sha)
    require_sha("merge", merge_sha)
    raw = _git("diff", "--no-renames", "--no-ext-diff", "--name-status", "-z", f"{base_sha}...{merge_sha}", "--")
    tokens = raw.decode("utf-8", "surrogateescape").split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2:
        raise RuntimeError("unparseable git diff --name-status output")
    return [(tokens[i][:1], tokens[i + 1]) for i in range(0, len(tokens), 2)]


def fork_path_rejections(entries: list[tuple[str, str]]) -> list[str]:
    rejections: list[str] = []
    for _, path in entries:
        if _CONTROL.search(path):
            rejections.append(f"{path!r}: control characters are not allowed in paths")
        elif not (path.startswith(BUNDLE_PREFIX) or path == INVENTORY_PATH):
            rejections.append(f"{path}: fork submissions may change only {BUNDLE_PREFIX} files and {INVENTORY_PATH}")
    return rejections


def tree_entries(sha: str, roots: tuple[str, ...] = CORPUS_ROOTS) -> list[TreeEntry]:
    require_sha("commit", sha)
    raw = _git("ls-tree", "-r", "-z", "--full-tree", sha, "--", *roots)
    entries: list[TreeEntry] = []
    for record in raw.decode("utf-8", "surrogateescape").split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        mode, kind, oid = meta.split(" ")
        entries.append(TreeEntry(mode, kind, oid, path))
    return entries


def mode_rejections(entries: list[TreeEntry]) -> list[str]:
    rejections: list[str] = []
    for entry in entries:
        if _CONTROL.search(entry.path):
            rejections.append(f"{entry.path!r}: control characters are not allowed in paths")
        elif entry.mode != REGULAR_MODE or entry.kind != "blob":
            rejections.append(f"{entry.path}: git mode {entry.mode} ({entry.kind}) is not a regular 100644 file")
    return rejections


def missing_candidates(changes: list[tuple[str, str]], entries: list[TreeEntry]) -> list[str]:
    present = {entry.path for entry in entries}
    roots = tuple(root.rstrip("/") + "/" for root in CORPUS_ROOTS if not root.endswith(".json"))
    return [
        f"{path}: changed path is absent from the candidate tree"
        for status, path in changes
        if status != _DELETED and (path.startswith(roots) or path in CORPUS_ROOTS) and path not in present
    ]


def _read_blobs(oids: list[str]) -> list[bytes]:
    request = ("\n".join(oids) + "\n").encode("ascii") if oids else b""
    proc = subprocess.run(["git", "cat-file", "--batch"], input=request, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git cat-file --batch failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    data = proc.stdout
    blobs: list[bytes] = []
    cursor = 0
    for oid in oids:
        end = data.index(b"\n", cursor)
        header = data[cursor:end].split(b" ")
        if len(header) != 3 or header[1] != b"blob":
            raise RuntimeError(f"object {oid} is not a blob")
        size = int(header[2])
        blobs.append(data[end + 1 : end + 1 + size])
        cursor = end + 1 + size + 1
    return blobs


def extract_entries(entries: list[TreeEntry], dest: Path) -> int:
    root = dest.resolve()
    blobs = _read_blobs([entry.oid for entry in entries])
    for entry, blob in zip(entries, blobs, strict=True):
        target = (root / entry.path).resolve()
        if not target.is_relative_to(root):
            raise RuntimeError(f"{entry.path}: escapes the candidate root")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    return len(entries)


def extract_candidate(base_sha: str, merge_sha: str, head_sha: str, dest: Path) -> list[str]:
    changes = changed_paths(base_sha, merge_sha)
    merge_entries = tree_entries(merge_sha)
    problems = mode_rejections(merge_entries)
    if head_sha != merge_sha:
        problems.extend(mode_rejections(tree_entries(head_sha)))
    problems.extend(missing_candidates(changes, merge_entries))
    if problems:
        return sorted(set(problems))
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    extract_entries(merge_entries, dest)
    return []


def _report(problems: list[str], heading: str) -> int:
    print(f"::error::{heading}", file=sys.stderr)
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fork-safe candidate intake helpers (trusted base code only).")
    sub = parser.add_subparsers(dest="command", required=True)
    guard = sub.add_parser("fork-guard", help="Refuse fork changes outside the bundle tree.")
    guard.add_argument("--base-sha", required=True)
    guard.add_argument("--merge-sha", required=True)
    extract = sub.add_parser("extract", help="Check git modes, then extract candidate blobs to a separate root.")
    extract.add_argument("--base-sha", required=True)
    extract.add_argument("--merge-sha", required=True)
    extract.add_argument("--head-sha", required=True)
    extract.add_argument("--dest", required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "fork-guard":
            rejections = fork_path_rejections(changed_paths(args.base_sha, args.merge_sha))
            if rejections:
                return _report(rejections, "Fork submissions must contain bundle files only; payload was not read")
            print("Fork change set is limited to the bundle tree.")
            return 0
        require_sha("head", args.head_sha)
        problems = extract_candidate(args.base_sha, args.merge_sha, args.head_sha, args.dest)
        if problems:
            return _report(problems, "Candidate tree refused before extraction")
        print(f"Extracted candidate data from {args.merge_sha} to {args.dest}")
        return 0
    except (RuntimeError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
