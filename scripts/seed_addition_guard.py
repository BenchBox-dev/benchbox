#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import yaml


def added_globs(policy: Mapping[str, Any], check: str) -> list[str]:
    entries = policy.get("evidence", {}).get("validated_additions", [])
    globs = [glob for entry in entries if entry.get("attested_by") == check for glob in entry["added"]]
    for glob in globs:
        if "**" in glob:
            raise ValueError(f"{glob}: '**' is not supported; list each directory depth instead")
    return globs


def glob_match(path: str, glob: str) -> bool:
    parts, patterns = path.split("/"), glob.split("/")
    return len(parts) == len(patterns) and all(map(fnmatchcase, parts, patterns))


def unread_additions(paths: Iterable[str], globs: Sequence[str]) -> list[str]:
    return [path for path in paths if any(glob_match(path, glob) for glob in globs)]


BUNDLES_PREFIX = "results-data/bundles/"
COMPANION_SUFFIXES = (".plans.json", ".tuning.json", ".manifest.json", ".override.json", ".applied.json")
SUBMISSION_MANIFEST = "submission-manifest.json"
RECORDED_ORIGINS = ("ci", "maintainer")
CI_ORIGIN = "ci"
ZERO_BLOB = "0" * 40


@dataclass(frozen=True)
class Change:
    status: str
    old_blob: str
    new_blob: str
    path: str


def is_primary_bundle(path: str) -> bool:
    name = path.rpartition("/")[2]
    return (
        path.startswith(BUNDLES_PREFIX)
        and name.endswith(".json")
        and name != SUBMISSION_MANIFEST
        and not name.endswith(COMPANION_SUFFIXES)
    )


def changes(repo: Path, base: str, head: str) -> list[Change]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-renames", "--raw", "--no-abbrev", "-z", f"{base}...{head}"],
        check=True,
        capture_output=True,
    ).stdout.decode()
    fields = listed.split("\0")
    parsed: list[Change] = []
    for header, path in zip(fields[0::2], fields[1::2]):
        _, _, old_blob, new_blob, status = header.lstrip(":").split(" ")
        parsed.append(Change(status[0], old_blob, new_blob, path))
    return parsed


BLOB_BATCH = 25


def blob_origins(repo: Path, blobs: Iterable[str]) -> dict[str, str | None]:
    unique = sorted(set(blobs))
    origins: dict[str, str | None] = {}
    for first in range(0, len(unique), BLOB_BATCH):
        batch = unique[first : first + BLOB_BATCH]
        out = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            input="".join(f"{blob}\n" for blob in batch).encode(),
            check=True,
            capture_output=True,
        ).stdout
        offset = 0
        for blob in batch:
            newline = out.index(b"\n", offset)
            _, kind, size = out[offset:newline].decode().split(" ")
            if kind != "blob":
                raise ValueError(f"{blob} is a {kind}, not a blob")
            start = newline + 1
            origins[blob] = recorded_origin(out[start : start + int(size)])
            offset = start + int(size) + 1
    return origins


def recorded_origin(content: bytes) -> str | None:
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    provenance = payload.get("provenance") if isinstance(payload, dict) else None
    source = provenance.get("source") if isinstance(provenance, dict) else None
    return str(source).strip().lower() if source is not None else None


@dataclass(frozen=True)
class Findings:
    unrecorded: list[str]
    claims_ci: list[str]


def origin_findings(repo: Path, base: str, head: str, globs: Sequence[str]) -> Findings:
    diff = changes(repo, base, head)
    moved = {change.old_blob for change in diff if change.status == "D"}
    candidates = [
        change
        for change in diff
        if change.status in ("A", "M") and is_primary_bundle(change.path) and change.new_blob != ZERO_BLOB
    ]
    origins = blob_origins(repo, [change.new_blob for change in candidates])
    unrecorded: list[str] = []
    claims_ci: list[str] = []
    for change in candidates:
        origin = origins[change.new_blob]
        if origin == CI_ORIGIN:
            claims_ci.append(change.path)
        elif (
            change.status == "A"
            and origin not in RECORDED_ORIGINS
            and change.new_blob not in moved
            and unread_additions([change.path], globs)
        ):
            unrecorded.append(change.path)
    return Findings(sorted(unrecorded), sorted(claims_ci))


VERIFIER_WORKFLOW = ".github/workflows/verify-seed-intake.yml"


def verifier_outcome(runs: Mapping[str, Any], repository: str, head: str) -> bool | None:
    mine = [
        run
        for run in runs.get("workflow_runs", [])
        if run.get("path") == VERIFIER_WORKFLOW
        and run.get("event") == "pull_request_target"
        and run.get("head_sha") == head
        and str(run.get("head_repository", {}).get("full_name", "")).lower() == repository.lower()
        and run.get("head_branch", "").startswith("chore/seed-corpus-")
    ]
    if any(run.get("status") != "completed" for run in mine):
        return None
    if not mine:
        return None
    return any(run.get("conclusion") == "success" for run in mine)


def gh_runs(repository: str, head: str) -> Mapping[str, Any]:
    out = subprocess.run(
        [
            "gh",
            "api",
            "-X",
            "GET",
            f"repos/{repository}/actions/workflows/verify-seed-intake.yml/runs",
            "-f",
            f"head_sha={head}",
            "-f",
            "event=pull_request_target",
            "-f",
            "per_page=100",
        ],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout
    return json.loads(out)


def await_verifier(
    repository: str,
    head: str,
    fetch: Callable[[str, str], Mapping[str, Any]] = gh_runs,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 60,
    interval: float = 15.0,
) -> bool:
    for attempt in range(attempts):
        outcome = verifier_outcome(fetch(repository, head), repository, head)
        if outcome is not None:
            return outcome
        if attempt + 1 < attempts:
            sleep(interval)
    return False


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prove result_source ci claims against a seed-corpus run and require new bundles to record their origin."
    )
    parser.add_argument("--policy", type=Path, default=Path(".github/review.yml"))
    parser.add_argument("--check", required=True, help="the attested_by check name")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repository", required=True)
    args = parser.parse_args(argv)

    policy = yaml.safe_load(args.policy.read_text(encoding="utf-8"))
    found = origin_findings(Path.cwd(), args.base, args.head, added_globs(policy, args.check))
    if found.unrecorded:
        print("\n".join(found.unrecorded))
        print(
            "::error::These new bundles record no provenance.source of ci or maintainer. Produce them with "
            "benchbox run (maintainer by default) or add the origin to the bundle's provenance block."
        )
        return 1
    if not found.claims_ci:
        print("No bundle claims the ci origin; maintainer and unrecorded origins need no proof.")
        return 0
    print("\n".join(found.claims_ci))
    if await_verifier(args.repository, args.head):
        print("The seed intake verifier matched every ci claim with the producer artifacts of a seed-corpus run.")
        return 0
    print(
        "::error::These bundles claim the ci origin, but the seed intake verifier did not match this head with "
        "a seed-corpus run on develop. Only a verified seed branch may claim ci; maintainer bundles record maintainer."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
