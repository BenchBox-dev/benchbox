#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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
VENDOR_PREFIX = BUNDLES_PREFIX + "vendor/"
MANIFEST_SUFFIX = ".manifest.json"
COMPANION_SUFFIXES = (".plans.json", ".tuning.json", MANIFEST_SUFFIX, ".override.json", ".applied.json")
SUBMISSION_MANIFEST = "submission-manifest.json"
PRODUCERS = ("ci", "manual")
CI_PRODUCER = "ci"
UNREAD_RESULT_SOURCES = ("internal", "community")
VENDOR_SEGMENT = "vendor"
STAMPED_VALUES = {"funding": "unspecified", "submitted_by": "maintainer", "manifest_version": "1.0"}
STAMPED_MANIFEST_KEYS = frozenset(
    {
        "bundle_file",
        "bundle_hash",
        "companion_hashes",
        "manifest_version",
        "producer",
        "funding",
        "result_source",
        "submitted_by",
    }
)
ZERO_BLOB = "0" * 40
BLOB_BATCH = 25
REGULAR_MODES = ("100644", "100755")


@dataclass(frozen=True)
class Change:
    status: str
    old_blob: str
    new_blob: str
    path: str
    new_mode: str


def is_primary_bundle(path: str) -> bool:
    name = path.rpartition("/")[2]
    return (
        path.startswith(BUNDLES_PREFIX)
        and name.endswith(".json")
        and name != SUBMISSION_MANIFEST
        and not name.endswith(COMPANION_SUFFIXES)
    )


def is_bundle_companion(path: str) -> bool:
    name = path.rpartition("/")[2]
    return path.startswith(BUNDLES_PREFIX) and name != SUBMISSION_MANIFEST and name.endswith(COMPANION_SUFFIXES)


def is_bundle_manifest(path: str) -> bool:
    return path.startswith(BUNDLES_PREFIX) and path.endswith((MANIFEST_SUFFIX, SUBMISSION_MANIFEST))


def manifest_path(bundle: str) -> str:
    return bundle.removesuffix(".json") + MANIFEST_SUFFIX


def changes(repo: Path, base: str, head: str) -> list[Change]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-renames", "--raw", "--no-abbrev", "-z", f"{base}...{head}"],
        check=True,
        capture_output=True,
    ).stdout.decode()
    fields = listed.split("\0")
    parsed: list[Change] = []
    for header, path in zip(fields[0::2], fields[1::2]):
        _, new_mode, old_blob, new_blob, status = header.lstrip(":").split(" ")
        parsed.append(Change(status[0], old_blob, new_blob, path, new_mode))
    return parsed


def blob_records(repo: Path, blobs: Iterable[str]) -> dict[str, dict[str, Any]]:
    unique = sorted(set(blobs))
    records: dict[str, dict[str, Any]] = {}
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
            records[blob] = parse_manifest(out[start : start + int(size)])
            offset = start + int(size) + 1
    return records


def parse_manifest(content: bytes) -> dict[str, Any]:
    try:
        manifest = json.loads(content)
    except ValueError:
        return {}
    return manifest if isinstance(manifest, dict) else {}


def stamped_only(record: Mapping[str, Any]) -> bool:
    allowed = STAMPED_MANIFEST_KEYS | (
        {"known_defects"} if recorded_field(record, "producer") == CI_PRODUCER else set()
    )
    return (
        set(record) <= allowed
        and record.get("result_source", "internal") in UNREAD_RESULT_SOURCES
        and all(record.get(key, value) == value for key, value in STAMPED_VALUES.items())
    )


def recorded_field(record: Mapping[str, Any], field: str) -> str | None:
    value = record.get(field)
    return value.strip().lower() if isinstance(value, str) else None


@dataclass(frozen=True)
class Findings:
    unrecorded: list[str]
    claims_ci: list[str]
    added: list[str]
    irregular: list[str]
    fresh: list[str]
    moved: list[str]
    records: dict[str, dict[str, Any]]


def orphan_companions(unread: Iterable[str], owners: Iterable[str], moved: Iterable[str]) -> list[str]:
    present = set(owners)
    relocated = set(moved)
    orphans = []
    for path in unread:
        suffix = next((suffix for suffix in COMPANION_SUFFIXES if path.endswith(suffix)), None)
        if suffix is not None and path not in relocated and path.removesuffix(suffix) + ".json" not in present:
            orphans.append(path)
    return orphans


def _in_commit(repo: Path, commit: str, path: str) -> bool:
    return (
        subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{commit}:{path}"], capture_output=True).returncode
        == 0
    )


def _name(path: str) -> str:
    return path.rpartition("/")[2]


def producer_findings(repo: Path, base: str, head: str) -> Findings:
    diff = changes(repo, base, head)
    merge_base = subprocess.run(
        ["git", "-C", str(repo), "merge-base", base, head], check=True, capture_output=True, encoding="utf-8"
    ).stdout.strip()
    removals: dict[tuple[str, str], list[str]] = {}
    removed_blobs: dict[str, str] = {}
    for change in diff:
        if change.status != "D" or change.path.startswith(VENDOR_PREFIX):
            continue
        if is_primary_bundle(change.path):
            removals.setdefault((_name(change.path), change.old_blob), []).append(change.path)
        if is_primary_bundle(change.path) or is_bundle_companion(change.path):
            removed_blobs[change.path] = change.old_blob
    arrivals = {change.path: change for change in diff if change.status == "A"}
    paired: set[str] = set()

    def sibling_moves(old_stem: str, new_stem: str) -> list[tuple[str, str]] | None:
        moves = []
        for suffix in COMPANION_SUFFIXES:
            old = old_stem + suffix
            if not _in_commit(repo, merge_base, old):
                continue
            new = arrivals.get(new_stem + suffix)
            if new is None or removed_blobs.get(old) != new.new_blob or new.path in paired:
                return None
            moves.append((old, new.path))
        return moves

    spent: set[str] = set()
    for new in sorted(path for path in arrivals if is_primary_bundle(path)):
        for old in removals.get((_name(new), arrivals[new].new_blob), []):
            moves = sibling_moves(old.removesuffix(".json"), new.removesuffix(".json")) if old not in spent else None
            if moves is not None and not any(arrived in paired or gone in spent for gone, arrived in moves):
                spent.update({old, *(gone for gone, _ in moves)})
                paired.update({new, *(arrived for _, arrived in moves)})
                break

    def relocated(change: Change) -> bool:
        return change.path in paired

    added_primaries = {
        change.path: change for change in diff if change.status == "A" and is_primary_bundle(change.path)
    }
    fresh = [path for path, change in added_primaries.items() if not relocated(change)]
    irregular = sorted(
        change.path
        for change in diff
        if change.path.startswith(BUNDLES_PREFIX)
        and change.status in ("A", "M", "T")
        and change.new_mode not in REGULAR_MODES
    )

    manifests = {
        change.path: change
        for change in diff
        if change.status in ("A", "M", "T") and is_bundle_manifest(change.path) and change.new_blob != ZERO_BLOB
    }
    records = blob_records(repo, [change.new_blob for change in manifests.values()])
    producers = {blob: recorded_field(record, "producer") for blob, record in records.items()}
    claims_ci = sorted(
        path
        for path, change in manifests.items()
        if producers[change.new_blob] == CI_PRODUCER and not relocated(change)
    )
    unrecorded = sorted(
        path
        for path in fresh
        if not (
            (sibling := manifests.get(manifest_path(path))) is not None and producers[sibling.new_blob] in PRODUCERS
        )
    )
    added = [change.path for change in diff if change.status == "A"]
    return Findings(
        unrecorded,
        claims_ci,
        added,
        irregular,
        fresh,
        [change.path for change in diff if change.status == "A" and relocated(change)],
        {path: records[change.new_blob] for path, change in manifests.items() if change.status == "A"},
    )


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
        description="Require every added bundle to record its producer and prove producer ci claims against a seed-corpus run."
    )
    parser.add_argument("--policy", type=Path, default=Path(".github/review.yml"))
    parser.add_argument("--check", required=True, help="the attested_by check name")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--head-repository", default=os.environ.get("PR_HEAD_REPOSITORY"))
    args = parser.parse_args(argv)

    policy = yaml.safe_load(args.policy.read_text(encoding="utf-8"))
    found = producer_findings(Path.cwd(), args.base, args.head)
    left_unread = unread_additions(found.added, added_globs(policy, args.check))
    print(f"{len(left_unread)} added files are left unread by the review policy and attested by {args.check}.")
    if left_unread and (args.head_repository or "").lower() != args.repository.lower():
        print("\n".join(left_unread))
        print(
            "::error::These additions do not come from a branch of this repository, and fork pull requests keep full review; "
            "the review policy leaves them unread."
        )
        return 1
    vendored = [path for path in left_unread if VENDOR_SEGMENT in path.split("/")]
    if vendored:
        print("\n".join(vendored))
        print("::error::These unread additions sit under a vendor path segment; vendor results keep the full review.")
        return 1
    foreign = [path for path in left_unread if path in found.records and not stamped_only(found.records[path])]
    if foreign:
        print("\n".join(foreign))
        print(
            "::error::These manifests carry fields or values beyond what the stager stamps (known_defects is allowed "
            "only with producer ci), or a result_source other than internal or community (vendor results keep the full review). Those values change a "
            "published result and the review policy leaves them unread; such bundles keep the full review."
        )
        return 1
    orphans = orphan_companions(left_unread, found.fresh, found.moved)
    if orphans:
        print("\n".join(orphans))
        print(
            "::error::These companion files are added without their bundle in the same pull request, so the bundle that vouches for them is not in this change."
        )
        return 1
    if found.irregular:
        print("\n".join(found.irregular))
        print(
            "::error::These files under results-data/bundles are not regular files; links and submodules are refused."
        )
        return 1
    if found.unrecorded:
        print("\n".join(found.unrecorded))
        print(
            "::error::These added bundles have no sibling manifest that records producer ci or manual. Stage them "
            "with scripts/stage_seed_corpus_bundle.py, which stamps manual unless the seed workflow stamps ci."
        )
        return 1
    if not found.claims_ci:
        print("No manifest claims producer ci; manual and unrecorded producers need no proof.")
        return 0
    print("\n".join(found.claims_ci))
    if await_verifier(args.repository, args.head):
        print("The seed intake verifier matched every ci claim with the producer artifacts of a seed-corpus run.")
        return 0
    print(
        "::error::These manifests claim producer ci, but the seed intake verifier did not match this head with "
        "a seed-corpus run on develop. Only a verified seed branch may claim ci; staged bundles record manual."
    )
    return 1


CI_WORKFLOW = ".github/workflows/ci.yml"
INVENTORY = "results-data/corpus-inventory.json"
REVIEWED = {"results-data/compliance-classes.json", "publication/ledger-seed.json"}


def comparison_receipt(
    repo: Path, event: Mapping[str, Any], env: Mapping[str, str], *, workspace: bool
) -> bytes | None:
    pr = event["pull_request"]
    number, repository = event["number"], env["GITHUB_REPOSITORY"]
    base, head, merge = pr["base"]["sha"], pr["head"]["sha"], env["GITHUB_SHA"]
    ref = f"refs/pull/{number}/merge"
    if not (
        type(number) is int
        and number > 0
        and pr["number"] == number
        and env["GITHUB_EVENT_NAME"] == "pull_request"
        and pr["base"]["ref"] == "develop"
        and pr["base"]["repo"]["full_name"] == pr["head"]["repo"]["full_name"] == repository == "BenchBox-dev/BenchBox"
        and env["GITHUB_REF"] == ref
        and env.get("GITHUB_WORKFLOW_REF") == f"{repository}/{CI_WORKFLOW}@{ref}"
        and env.get("GITHUB_WORKFLOW_SHA") == merge
        and env.get("GITHUB_JOB") == ("short-checks" if workspace else "results-data")
        and env["GITHUB_RUN_ATTEMPT"] == "1"
        and re.fullmatch(r"[1-9][0-9]*", env["GITHUB_RUN_ID"])
        and all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head, merge))
    ):
        return None
    parents = subprocess.check_output(["git", "show", "-s", "--format=%H %P", "HEAD"], cwd=repo).decode().split()
    if parents != [merge, base, head]:
        return None
    candidate = changes(repo, base, head)
    if not candidate or changes(repo, base, merge) != candidate:
        return None
    policy = yaml.safe_load(subprocess.check_output(["git", "show", f"{base}:.github/review.yml"], cwd=repo))
    entries = policy.get("evidence", {}).get("validated_additions", [])
    if len(entries) != 1:
        return None
    entry = entries[0]
    if (
        entry["name"] != "results-seed-bundles"
        or set(entry["derived"]) != {INVENTORY}
        or set(entry["reviewed"]) != REVIEWED
    ):
        return None
    added = set(unread_additions((c.path for c in candidate if c.status == "A"), added_globs(policy, "results-data")))
    if not any(is_primary_bundle(path) for path in added):
        return None
    for c in candidate:
        if c.new_mode != "100644" or VENDOR_SEGMENT in c.path.split("/") or not re.fullmatch(r"[\w./-]+", c.path):
            return None
        if c.path in added:
            if not c.path.startswith(BUNDLES_PREFIX):
                return None
        elif c.path not in REVIEWED | {INVENTORY} or c.status != "M":
            return None

    files = {}
    for c in candidate:
        if c.path in REVIEWED:
            continue
        if workspace:
            path = repo / c.path
            if path.is_symlink() or not path.is_file():
                return None
            with path.open("rb") as stream:
                files[c.path] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            with subprocess.Popen(["git", "cat-file", "blob", c.new_blob], cwd=repo, stdout=subprocess.PIPE) as proc:
                assert proc.stdout is not None
                files[c.path] = hashlib.file_digest(proc.stdout, "sha256").hexdigest()
                if proc.wait():
                    raise ValueError("could not read comparison blob")
    receipt = {
        "schema_version": 1,
        "repository": repository,
        "pr_number": number,
        "base_sha": base,
        "head_sha": head,
        "merge_sha": merge,
        "workflow": CI_WORKFLOW,
        "job": "results-data",
        "run_id": int(env["GITHUB_RUN_ID"]),
        "run_attempt": 1,
        "files": files,
    }
    return json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()


def receipt_output(mode: str) -> None:
    env = os.environ
    workspace = mode == "validated-digest"
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
    receipt = comparison_receipt(Path.cwd(), event, env, workspace=workspace)
    if receipt is None:
        return
    digest = hashlib.sha256(receipt).hexdigest()
    if workspace:
        output = f"digest={digest}"
    elif digest == env["VALIDATED_DIGEST"]:
        with (Path(env["RUNNER_TEMP"]) / "receipt.json").open("xb") as target:
            target.write(receipt)
        output = "matched=true"
    else:
        return
    with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as outputs:
        print(output, file=outputs)


if __name__ == "__main__":
    if sys.argv[1:] in (["validated-digest"], ["comparison-receipt"]):
        receipt_output(sys.argv[1])
    else:
        sys.exit(main())
