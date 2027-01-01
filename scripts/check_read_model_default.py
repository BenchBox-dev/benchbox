#!/usr/bin/env python3

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = "_project/scripts/explorer_pipeline/contract.py"
DEFAULT_NAME = "EXPLORER_READ_MODEL_VERSION"
SITE_DEPLOY_SOURCE_URL = (
    "https://raw.githubusercontent.com/BenchBox-dev/benchbox-site/main/explorer/scripts/explorer-build-contract.mjs"
)
FETCH_TIMEOUT_SECONDS = 20
EXIT_REFUSED = 1
EXIT_ERROR = 2
PLAIN_VALUE_NODES = (ast.Constant, ast.Tuple, ast.List, ast.Dict, ast.Set, ast.Name, ast.Load)
CLI_DESCRIPTION = "Refuse a change of the default Explorer read model to a version site deploys cannot build."


class SiteUnreadableError(RuntimeError):
    pass


def default_version(source: str) -> int:
    constants: dict[str, int] = {}
    for node in ast.parse(source, CONTRACT_PATH).body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and all(isinstance(part, PLAIN_VALUE_NODES) for part in ast.walk(node.value))
        ):
            raise ValueError(
                f"{CONTRACT_PATH} line {node.lineno} is not a plain constant assignment, so the check cannot tell "
                f"what {DEFAULT_NAME} ends up as"
            )
        name, value = node.targets[0].id, node.value
        if isinstance(value, ast.Constant) and type(value.value) is int:
            constants[name] = value.value
        elif isinstance(value, ast.Name) and value.id in constants:
            constants[name] = constants[value.id]
        else:
            constants.pop(name, None)
    version = constants.get(DEFAULT_NAME)
    if version is None:
        raise ValueError(f"{CONTRACT_PATH} does not set {DEFAULT_NAME} to an integer")
    return version


def base_source(root: Path, base_ref: str) -> str:
    return subprocess.run(
        ["git", "show", f"{base_ref}:{CONTRACT_PATH}"],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout


def fetch_site_source(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "BenchBox-Read-Model-Default"})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            return response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, OSError) as error:
        raise SiteUnreadableError(f"cannot fetch {url}: {error}") from error


def site_range(source: str) -> tuple[int, int]:
    bounds = []
    for name in ("MINIMUM_READ_MODEL_VERSION", "LATEST_READ_MODEL_VERSION"):
        match = re.search(rf"^export const {name} = (\d+);", source, re.MULTILINE)
        if match is None:
            raise SiteUnreadableError(
                f"the site's explorer-build-contract.mjs has no line 'export const {name} = <integer>;'"
            )
        bounds.append(int(match.group(1)))
    lowest, latest = bounds
    if lowest > latest:
        raise SiteUnreadableError(f"the site declares an impossible range, {lowest} through {latest}")
    return lowest, latest


def refusal(base: int, head: int, lowest: int, latest: int) -> str:
    return (
        f"This pull request changes the default Explorer read model from {base} to {head}, but benchbox-site main "
        f"reads {lowest} through {latest}. Every site deploy builds from that branch, so merging this would make "
        "them all fail.\n"
        "Do it in this order:\n"
        f"  1. make {head} selectable in {CONTRACT_PATH} and leave the default at {base};\n"
        f"  2. teach benchbox-site to read {head}, and merge that to its main branch (then check that its deploy succeeds);\n"
        "  3. then change the default here and re-run this check."
    )


def main(argv: Sequence[str] | None = None, fetch: Callable[[str], str] = fetch_site_source) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    try:
        before = base_source(args.root, args.base_ref)
        after = (args.root / CONTRACT_PATH).read_text(encoding="utf-8")
        if before == after:
            print(f"default read model unchanged: {CONTRACT_PATH} is the same as in {args.base_ref}")
            return 0
        base, head = default_version(before), default_version(after)
    except (subprocess.CalledProcessError, OSError, ValueError) as error:
        print(f"Cannot compare the default read model with {args.base_ref}: {error}", file=sys.stderr)
        return EXIT_ERROR
    if head == base:
        print(f"default read model unchanged at {head}")
        return 0
    try:
        lowest, latest = site_range(fetch(SITE_DEPLOY_SOURCE_URL))
    except SiteUnreadableError as error:
        print(
            f"Cannot confirm that benchbox-site main reads read model {head}: {error}\n"
            f"This pull request changes the default from {base} to {head}, so the check refuses instead of guessing. "
            "Re-run the job once GitHub is reachable. If the site moved or renamed its supported range, update "
            "scripts/check_read_model_default.py.",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    if lowest <= head <= latest:
        print(f"default read model {base} -> {head} accepted: benchbox-site main reads {lowest} through {latest}")
        return 0
    print(refusal(base, head, lowest, latest), file=sys.stderr)
    return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
