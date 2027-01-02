#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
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
PLANS_SUFFIX = ".plans.json"
COMPANION_SUFFIXES = (".plans.json", ".tuning.json", MANIFEST_SUFFIX, ".override.json", ".applied.json")
SUBMISSION_MANIFEST = "submission-manifest.json"
PRODUCERS = ("ci", "manual")
CI_PRODUCER = "ci"
UNREAD_RESULT_SOURCES = ("internal", "community")
VENDOR_SEGMENT = "vendor"
MANAGED_RUNTIME_TYPES = frozenset({"managed_cloud", "serverless"})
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
UNRANKING_KEYS = frozenset({"known_defects", "known_defect_reason"})
NEW_UNRANKING_MANIFEST_KEYS = UNRANKING_KEYS | {
    "bundle_file",
    "bundle_hash",
    "companion_hashes",
    "manifest_version",
    "result_source",
}
REVIEWED_OUTCOMES = "results-data/compliance-classes.json"
CHECKED_DECLARATION_VALUES = {"plan_tier": "paid", "self_run": True}
CHECKED_DECLARATION_KEYS = frozenset({*CHECKED_DECLARATION_VALUES, "repeatable_with_benchbox_version"})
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
    allowed = (
        STAMPED_MANIFEST_KEYS
        | CHECKED_DECLARATION_KEYS
        | ({"known_defects"} if recorded_field(record, "producer") == CI_PRODUCER else set())
    )
    required = STAMPED_VALUES | CHECKED_DECLARATION_VALUES
    return (
        set(record) <= allowed
        and record.get("result_source", "internal") in UNREAD_RESULT_SOURCES
        and all(record.get(key, value) == value for key, value in required.items())
    )


def checked_provenance_only(bundle: Mapping[str, Any]) -> bool:
    provenance = bundle.get("provenance", {})
    return (
        isinstance(provenance, dict)
        and set(provenance) <= {"source", *CHECKED_DECLARATION_VALUES}
        and all(provenance.get(key, value) == value for key, value in CHECKED_DECLARATION_VALUES.items())
    )


QUIET_RUN = "BENCHBOX_HEAVY_MAX_LOAD_RATIO=1 make heavy-run CMD='...' HEAVY_ADMIT_WAIT=60"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def unproven_quiet_start(bundle: Mapping[str, Any]) -> str | None:
    environment = _mapping(bundle.get("environment"))
    if _mapping(environment.get("platform_runtime")).get("runtime_type") in MANAGED_RUNTIME_TYPES:
        return None
    averages = _mapping(_mapping(environment.get("host_load")).get("start")).get("load_average")
    cpus = environment.get("cpu_count")
    if (
        type(cpus) is not int
        or cpus <= 0
        or not isinstance(averages, list)
        or len(averages) != 3
        or not all(type(value) in (int, float) and 0 <= value < math.inf for value in averages)
    ):
        return "does not record how busy the machine was when it started"
    for minutes, average in ((1, averages[0]), (5, averages[1])):
        if average > cpus:
            return f"started at a {minutes}-minute load average of {average:g} on a machine with {cpus} CPUs"
    return None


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
    unranking: list[str]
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


def bundle_paths(repo: Path, commit: str) -> set[str]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--name-only", commit, "--", BUNDLES_PREFIX],
        check=True,
        capture_output=True,
    ).stdout.decode()
    return set(listed.split("\0"))


def withdraws_only_its_plans(
    present: set[str],
    change: Change,
    statuses: Mapping[str, str],
    records: Mapping[str, Mapping[str, Any]],
) -> bool:
    if change.status != "M" or not change.path.endswith(MANIFEST_SUFFIX):
        return False
    stem = change.path.removesuffix(MANIFEST_SUFFIX)
    plans, primary = stem + PLANS_SUFFIX, stem + ".json"
    if statuses.get(plans) != "D" or primary in statuses or primary not in present:
        return False
    before = records[change.old_blob]
    hashes = before.get("companion_hashes")
    if not isinstance(hashes, dict) or _name(plans) not in hashes:
        return False
    kept = {name: digest for name, digest in hashes.items() if name != _name(plans)}
    expected = {**before, "companion_hashes": kept}
    return json.dumps(records[change.new_blob], sort_keys=True) == json.dumps(expected, sort_keys=True)


def only_unranks_its_bundle(
    present: set[str],
    change: Change,
    statuses: Mapping[str, str],
    records: Mapping[str, Mapping[str, Any]],
) -> bool:
    if change.status not in ("A", "M") or not change.path.endswith(MANIFEST_SUFFIX):
        return False
    primary = change.path.removesuffix(MANIFEST_SUFFIX) + ".json"
    if primary in statuses or primary not in present:
        return False
    after = records[change.new_blob]
    defects = after.get("known_defects")
    if not isinstance(defects, list) or not defects:
        return False
    if change.status == "A":
        return (
            set(after) <= NEW_UNRANKING_MANIFEST_KEYS
            and after.get("result_source") == "internal"
            and statuses.get(REVIEWED_OUTCOMES) == "M"
        )
    other_fields = {key: value for key, value in after.items() if key not in UNRANKING_KEYS}
    return json.dumps(other_fields, sort_keys=True) == json.dumps(records[change.old_blob], sort_keys=True)


def stale_plan_claims(repo: Path, head: str, present: set[str], diff: Iterable[Change]) -> list[str]:
    stale = []
    for change in diff:
        if change.status != "D" or not change.path.endswith(PLANS_SUFFIX):
            continue
        manifest = change.path.removesuffix(PLANS_SUFFIX) + MANIFEST_SUFFIX
        if manifest not in present:
            continue
        spec = f"{head}:{manifest}"
        record = blob_records(repo, [spec])[spec]
        hashes = record.get("companion_hashes")
        if recorded_field(record, "producer") == CI_PRODUCER and isinstance(hashes, dict):
            if _name(change.path) in hashes:
                stale.append(manifest)
    return stale


def dropped_claims(repo: Path, present: set[str], diff: Iterable[Change], moved: set[str]) -> list[str]:
    removed = {change.path: change.old_blob for change in diff if change.status == "D"}
    arrived = {change.new_blob for change in diff if change.status == "A" and is_primary_bundle(change.path)}
    deleted = {}
    for path, blob in removed.items():
        primary = path.removesuffix(MANIFEST_SUFFIX) + ".json"
        if path.endswith(MANIFEST_SUFFIX) and path not in moved:
            if primary in present or removed.get(primary) in arrived:
                deleted[path] = blob
    records = blob_records(repo, deleted.values())
    return [path for path, blob in deleted.items() if recorded_field(records[blob], "producer") == CI_PRODUCER]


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
    records = blob_records(
        repo,
        [change.new_blob for change in manifests.values()]
        + [change.old_blob for change in manifests.values() if change.status != "A"],
    )
    producers = {blob: recorded_field(record, "producer") for blob, record in records.items()}
    statuses = {change.path: change.status for change in diff}
    present = bundle_paths(repo, head)

    unranking = [
        path for path, change in manifests.items() if only_unranks_its_bundle(present, change, statuses, records)
    ]

    def needs_proof(change: Change) -> bool:
        claimed = producers[change.new_blob] == CI_PRODUCER
        had_claim = change.status != "A" and producers[change.old_blob] == CI_PRODUCER
        if not (claimed or had_claim) or relocated(change):
            return False
        return change.path not in unranking and not withdraws_only_its_plans(present, change, statuses, records)

    claims_ci = sorted(
        {path for path, change in manifests.items() if needs_proof(change)}
        | set(stale_plan_claims(repo, head, present, diff))
        | set(dropped_claims(repo, present, diff, spent))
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
        unranking,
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


def _quiet_start_failures(repo: Path, head: str, found: Findings) -> list[str]:
    ours = {}
    for path in found.fresh:
        record = found.records.get(manifest_path(path), {})
        if recorded_field(record, "producer") == CI_PRODUCER:
            continue
        if recorded_field(record, "result_source") in (None, "internal"):
            ours[f"{head}:{path}"] = path
    return [
        f"{ours[spec]}: {reason}"
        for spec, bundle in blob_records(repo, ours).items()
        if (reason := unproven_quiet_start(bundle)) is not None
    ]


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
    left_unread = [path for path in left_unread if path not in found.unranking]
    foreign = [path for path in left_unread if path in found.records and not stamped_only(found.records[path])]
    if foreign:
        print("\n".join(foreign))
        print(
            "::error::These manifests carry fields or values beyond what the stager stamps and results-data checks (known_defects is allowed "
            "only with producer ci), or a result_source other than internal or community (vendor results keep the full review). Those values change a "
            "published result and the review policy leaves them unread; such bundles keep the full review."
        )
        return 1
    specs = {f"{args.head}:{path}": path for path in left_unread if is_primary_bundle(path)}
    declaring = [
        specs[spec] for spec, bundle in blob_records(Path.cwd(), specs).items() if not checked_provenance_only(bundle)
    ]
    if declaring:
        print("\n".join(declaring))
        print(
            "::error::These result files carry provenance beyond their source and the declarations results-data checks. The "
            "validator reads it like the manifest and the review policy leaves it unread; such bundles keep the full review."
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
    unquiet = _quiet_start_failures(Path.cwd(), args.head, found)
    if unquiet:
        print("\n".join(unquiet))
        print(
            "::error::These runs on our own machines did not start on a machine that was recorded as quiet, so the "
            f"results policy (rule 8) does not publish them. Run them again with {QUIET_RUN}, which waits for a quiet "
            "machine."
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
        "::error::These manifests claim or claimed producer ci, but the seed intake verifier did not match this head "
        "with a seed-corpus run on develop. Only a verified seed branch may claim ci; staged bundles record manual. "
        "Any other branch may only delete a .plans.json companion and remove that one companion_hashes entry, "
        "leaving the primary bundle and every other manifest field unchanged."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
