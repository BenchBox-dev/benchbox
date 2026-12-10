#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from fnmatch import fnmatchcase
from io import BytesIO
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


def added_paths(repo: Path, base: str, head: str) -> list[str]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-renames", "--diff-filter=A", "--name-only", "-z", f"{base}...{head}"],
        check=True,
        capture_output=True,
    ).stdout.decode()
    return [path for path in listed.split("\0") if path]


BUNDLE_ROOT = "results-data/bundles/"
MANIFEST_SUFFIX = ".manifest.json"
COMPANION_SUFFIXES = (".plans.json", ".tuning.json", ".applied.json", ".override.json", MANIFEST_SUFFIX)
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
VALIDATOR_TREE_PATHS = ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "scripts", "benchbox")

Validator = Callable[[Mapping[str, bytes]], bool]


def sidecar_path(bundle: str) -> str:
    return f"{bundle.removesuffix('.json')}{MANIFEST_SUFFIX}"


def owner_submission_bundles(unread: Sequence[str], added: Iterable[str]) -> list[str] | None:
    added_set = set(added)
    bundles: list[str] = []
    for path in unread:
        if not path.startswith(BUNDLE_ROOT):
            return None
        if path.endswith(MANIFEST_SUFFIX):
            if f"{path.removesuffix(MANIFEST_SUFFIX)}.json" not in added_set:
                return None
        elif path.endswith(COMPANION_SUFFIXES):
            return None
        else:
            bundles.append(path)
    if not bundles or any(sidecar_path(bundle) not in added_set for bundle in bundles):
        return None
    return bundles


def file_at(repo: Path, rev: str, path: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], check=True, capture_output=True).stdout


def declares_internal_source(bundle: str, manifest: bytes) -> bool:
    try:
        declared = json.loads(manifest)
    except ValueError:
        return False
    return (
        isinstance(declared, dict)
        and declared.get("result_source") == "internal"
        and declared.get("submitted_by") == "maintainer"
        and declared.get("bundle_file") == Path(bundle).name
    )


def base_validator(repo: Path, base: str) -> Validator:
    def validate(files: Mapping[str, bytes]) -> bool:
        archive = subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", base, "--", *VALIDATOR_TREE_PATHS],
            capture_output=True,
        ).stdout
        with tempfile.TemporaryDirectory() as scratch:
            tree, payload = Path(scratch, "validator"), Path(scratch, "payload")
            tree.mkdir()
            with tarfile.open(fileobj=BytesIO(archive)) as tar:
                tar.extractall(tree, filter="data")
            for name, content in files.items():
                target = payload / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            bundles = [str(payload / name) for name in files if not name.endswith(MANIFEST_SUFFIX)]
            return (
                subprocess.run(
                    [
                        "uv",
                        "run",
                        "--frozen",
                        "python",
                        "scripts/validate_submission.py",
                        "--require-manifest",
                        *bundles,
                    ],
                    cwd=tree,
                ).returncode
                == 0
            )

    return validate


def internal_submission_files(repo: Path, head: str, bundles: Sequence[str]) -> dict[str, bytes] | None:
    files: dict[str, bytes] = {}
    for bundle in bundles:
        manifest = file_at(repo, head, sidecar_path(bundle))
        if not declares_internal_source(bundle, manifest):
            return None
        files[bundle] = file_at(repo, head, bundle)
        files[sidecar_path(bundle)] = manifest
    return files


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
        description="Refuse added files the review policy leaves unread unless the seed intake verifier matched them."
    )
    parser.add_argument("--policy", type=Path, default=Path(".github/review.yml"))
    parser.add_argument("--check", required=True, help="the attested_by check name")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repository", required=True)
    args = parser.parse_args(argv)

    policy = yaml.safe_load(args.policy.read_text(encoding="utf-8"))
    repo = Path.cwd()
    added = added_paths(repo, args.base, args.head)
    unread = unread_additions(added, added_globs(policy, args.check))
    if not unread:
        print("No added file is one the review policy leaves unread.")
        return 0
    print("\n".join(unread))
    owner_bundles = owner_submission_bundles(unread, added)
    maintainer_submission = (
        os.environ.get("HEAD_REPOSITORY", "").lower() == args.repository.lower()
        and os.environ.get("AUTHOR_ASSOCIATION") in MAINTAINER_ASSOCIATIONS
    )
    internal = (
        internal_submission_files(repo, args.head, owner_bundles)
        if owner_bundles is not None and maintainer_submission
        else None
    )
    if internal is not None:
        if base_validator(repo, args.base)(internal):
            print("Every added file is an internally staged bundle that passed validation against its manifest.")
            return 0
        print("::error::An internally staged bundle failed validation against its manifest.")
        return 1
    if await_verifier(args.repository, args.head):
        print("The seed intake verifier matched every added file with the scheduled producer artifacts.")
        return 0
    print(
        "::error::The review policy leaves these added files unread, but the seed intake verifier did not "
        "match this head with a scheduled seed-corpus run. Only a verified scheduled seed branch may add them."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
