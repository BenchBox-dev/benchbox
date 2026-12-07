#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

REPORT_VERSION = 2
BUNDLES_PREFIX = "results-data/bundles/"
INVENTORY_PATH = "results-data/corpus-inventory.json"
COMPLIANCE_PATH = "results-data/compliance-classes.json"
LEDGER_PATH = "publication/ledger-seed.json"
DERIVED_PATHS = (INVENTORY_PATH, COMPLIANCE_PATH, LEDGER_PATH)
COMPANION_SUFFIXES = (".plans.json", ".tuning.json")
REGULAR_MODE = "100644"
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ELIGIBLE = "eligible"
LEDGER_FREE_FIELDS = ("generated_at", "source_resolved_at")
LEDGER_MAIN_SOURCE = "working-tree"


class Refusal(Exception):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(payload: Any) -> str:
    return sha256_hex(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def load_ledger_module() -> Any:
    path = Path(__file__).resolve().parent / "publication" / "create_ledger_seed.py"
    spec = importlib.util.spec_from_file_location("verify_seed_intake_ledger_seed", path)
    if spec is None or spec.loader is None:
        raise Refusal(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Git:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env["GIT_OPTIONAL_LOCKS"] = "0"

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        proc = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(self.repo), *args],
            capture_output=True,
            check=False,
            env=self.env,
        )
        if check and proc.returncode != 0:
            raise Refusal(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
        return proc

    def commit(self, rev: str) -> str:
        return self.run("rev-parse", "--verify", f"{rev}^{{commit}}").stdout.decode().strip()

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return self.run("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0

    def blob(self, commit: str, path: str) -> bytes:
        return self.run("cat-file", "blob", f"{commit}:{path}").stdout

    def diff(self, base: str, head: str) -> list[tuple[str, str, str, str]]:
        out = self.run("diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", base, head).stdout
        fields = out.split(b"\0")
        changes: list[tuple[str, str, str, str]] = []
        for index in range(0, len(fields) - 1, 2):
            meta = fields[index].decode().lstrip(":").split(" ")
            changes.append((meta[4], meta[0], meta[1], fields[index + 1].decode("utf-8")))
        return changes


def json_object(data: bytes, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise Refusal(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise Refusal(f"{label} is not a JSON object")
    return payload


def read_flat_directory(directory: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for entry in sorted(os.scandir(directory), key=lambda item: item.name):
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            raise Refusal(f"{entry.path} is not a regular file")
        files[entry.name] = Path(entry.path).read_bytes()
    return files


class Cell:
    def __init__(self, suffix: str, files: dict[str, bytes], status: dict[str, bytes] | None) -> None:
        parts = suffix.split("--")
        if (
            len(parts) != 3
            or not parts[2].startswith("sf")
            or not all(SEGMENT_RE.fullmatch(p) for p in (*parts[:2], parts[2][2:]))
        ):
            raise Refusal(f"artifact suffix {suffix!r} is not <benchmark>--<platform>--sf<scale>")
        self.benchmark, self.platform, self.scale = parts[0], parts[1], parts[2][2:]
        self.label = f"{self.benchmark} / {self.platform} / sf{self.scale}"
        self.prefix = f"{BUNDLES_PREFIX}{self.benchmark}/{self.platform}/sf{self.scale}/"
        self.files = files
        if status is None:
            raise Refusal(f"{suffix}: bundle artifact has no status artifact")
        if set(status) != {f"{suffix}.txt"}:
            raise Refusal(f"{suffix}: status artifact must contain exactly {suffix}.txt")
        text = status[f"{suffix}.txt"].decode("utf-8")
        fields = text.removesuffix("\n").split("\t")
        if not text.endswith("\n") or text.count("\n") != 1 or len(fields) != 2 or not fields[1]:
            raise Refusal(f"{suffix}: status file is not a single <cell>\\t<reason> line")
        if fields[0] != self.label:
            raise Refusal(f"{suffix}: status file names cell {fields[0]!r}")
        self.reason = fields[1]


def scan_cells(root: Path) -> list[Cell]:
    if root.is_symlink() or not root.is_dir():
        raise Refusal(f"artifacts root {root} is not a real directory")
    bundles: dict[str, dict[str, bytes]] = {}
    statuses: dict[str, dict[str, bytes]] = {}
    for entry in sorted(os.scandir(root), key=lambda item: item.name):
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            raise Refusal(f"artifacts root entry {entry.name} is not a real directory")
        for prefix, target in (("seed-bundle--", bundles), ("seed-status--", statuses)):
            if entry.name.startswith(prefix):
                target[entry.name[len(prefix) :]] = read_flat_directory(Path(entry.path))
                break
        else:
            raise Refusal(f"unexpected artifacts root entry {entry.name}")
    return [Cell(suffix, bundles.get(suffix, {}), statuses.get(suffix)) for suffix in sorted(bundles | statuses)]


def file_role(name: str) -> str | None:
    if not SEGMENT_RE.fullmatch(name) or not name.endswith(".json"):
        return None
    if name.endswith(COMPANION_SUFFIXES):
        return "companion"
    if name.endswith((".manifest.json", ".applied.json", ".override.json")):
        return None
    return "primary"


def primary_name(name: str) -> str:
    for suffix in COMPANION_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)] + ".json"
    return name


def collect_new_files(cells: list[Cell], errors: list[str]) -> dict[str, bytes]:
    new_files: dict[str, bytes] = {}
    for cell in cells:
        if cell.reason != ELIGIBLE:
            if cell.files:
                errors.append(f"{cell.label}: status {cell.reason!r} but files were uploaded")
            continue
        run_ids: dict[str, Any] = {}
        for name, data in cell.files.items():
            path = cell.prefix + name
            role = file_role(name)
            if role is None:
                errors.append(f"{path}: file name is not an allowed primary or companion")
                continue
            new_files[path] = data
            if role == "companion":
                continue
            try:
                run = json_object(data, path).get("run")
            except Refusal as exc:
                errors.append(str(exc))
                continue
            run_id = run.get("id") if isinstance(run, dict) else None
            if not isinstance(run_id, str) or run_id != name[: -len(".json")].rpartition("_")[2]:
                errors.append(f"{path}: run.id {run_id!r} does not match the file name run ID")
            run_ids[name] = run_id
        if not run_ids:
            errors.append(f"{cell.label}: eligible cell contributes no primary file")
        for name, data in cell.files.items():
            if file_role(name) != "companion":
                continue
            owner = primary_name(name)
            try:
                payload = json_object(data, cell.prefix + name)
            except Refusal as exc:
                errors.append(str(exc))
                continue
            if owner not in run_ids:
                errors.append(f"{cell.prefix + name}: companion has no primary {owner} in the same cell")
            elif payload.get("run_id") != run_ids[owner]:
                errors.append(f"{cell.prefix + name}: run_id does not match primary run {run_ids[owner]!r}")
    return new_files


def check_diff(
    git: Git, base: str, head: str, new_files: dict[str, bytes], errors: list[str]
) -> dict[str, dict[str, str]]:
    added: set[str] = set()
    modified: set[str] = set()
    for status, old_mode, new_mode, path in git.diff(base, head):
        if path in DERIVED_PATHS and (status, old_mode, new_mode) == ("M", REGULAR_MODE, REGULAR_MODE):
            modified.add(path)
        elif path in new_files and (status, new_mode) == ("A", REGULAR_MODE):
            added.add(path)
        else:
            errors.append(f"{path}: disallowed change ({status} {old_mode}->{new_mode})")
    for path in sorted(set(new_files) - added):
        errors.append(f"{path}: in the trusted artifacts but not added by the head commit")
    for path in sorted(set(DERIVED_PATHS) - modified):
        errors.append(f"{path}: derived file is not modified by the head commit")
    for path in sorted(added):
        if git.blob(head, path) != new_files[path]:
            errors.append(f"{path}: head bytes differ from the trusted artifact")
    return {
        path: {"base_sha256": sha256_hex(git.blob(base, path)), "head_sha256": sha256_hex(git.blob(head, path))}
        for path in DERIVED_PATHS
    }


def check_inventory(base_doc: dict[str, Any], head_doc: dict[str, Any], errors: list[str]) -> None:
    head_by_file = {entry["file"]: entry for entry in head_doc.get("bundles", [])}
    for entry in base_doc.get("bundles", []):
        if head_by_file.get(entry["file"]) != entry:
            errors.append(f"{INVENTORY_PATH}: existing entry {entry['file']} is removed or changed")


def split_ranks(entry: Any) -> tuple[Any, dict[tuple[str, str], tuple[Any, Any]]]:
    stripped = deepcopy(entry)
    slots: dict[tuple[str, str], tuple[Any, Any]] = {}
    for section in ("today", "rule"):
        ranks = stripped.get(section, {}).get("ranks") if isinstance(stripped, dict) else None
        for lane, rank in ranks.items() if isinstance(ranks, dict) else ():
            if isinstance(rank, dict):
                slots[(section, lane)] = (rank.pop("rank", None), rank.pop("total", None))
    return stripped, slots


def check_compliance(
    base_doc: dict[str, Any], head_doc: dict[str, Any], new_primaries: set[str], errors: list[str]
) -> dict[str, Any]:
    if base_doc.get("schema_version") != head_doc.get("schema_version"):
        errors.append(f"{COMPLIANCE_PATH}: schema_version changed")
    base_results = base_doc.get("results", {})
    head_results = head_doc.get("results", {})
    for name in sorted(set(base_results) - set(head_results)):
        errors.append(f"{COMPLIANCE_PATH}: withdraws {name}")
    added = set(head_results) - set(base_results)
    if added != new_primaries:
        errors.append(f"{COMPLIANCE_PATH}: added results differ from the new primary files")
    reranked: list[list[str]] = []
    for name in sorted(set(base_results) & set(head_results)):
        old, old_slots = split_ranks(base_results[name])
        new, new_slots = split_ranks(head_results[name])
        if old != new or set(old_slots) != set(new_slots):
            errors.append(f"{COMPLIANCE_PATH}: {name} changes more than rank and total")
            continue
        if any(isinstance(old_slots[key][0], int) != isinstance(new_slots[key][0], int) for key in old_slots):
            errors.append(f"{COMPLIANCE_PATH}: {name} gains or loses a rank")
        if old_slots != new_slots:
            reranked.append([name, digest_of(base_results[name]), digest_of(head_results[name])])
    return {"results_reranked": len(reranked), "results_reranked_sha256": digest_of(reranked)}


def check_ledger(
    git: Git,
    base: str,
    head: str,
    accepted_ref: str,
    accepted_sha: str,
    errors: list[str],
) -> dict[str, Any]:
    base_ledger = json_object(git.blob(base, LEDGER_PATH), f"base {LEDGER_PATH}")
    head_ledger = json_object(git.blob(head, LEDGER_PATH), f"head {LEDGER_PATH}")
    base_source = str(base_ledger.get("source"))
    source = str(head_ledger.get("source"))
    if not (COMMIT_RE.fullmatch(base_source) and COMMIT_RE.fullmatch(source)):
        raise Refusal(f"{LEDGER_PATH}: base and head ledgers must record immutable source commits")
    if git.commit(source) != source or not git.is_ancestor(source, accepted_sha):
        raise Refusal(f"{LEDGER_PATH}: head source {source} is not reachable from {accepted_ref}")
    if not git.is_ancestor(base_source, source):
        raise Refusal(f"{LEDGER_PATH}: head source {source} is older than base source {base_source}")
    ledger_module = load_ledger_module()
    try:
        expected = ledger_module.build_seed(source, repo_root=git.repo, main_ref=head, expect_source=source)
    except (ledger_module.LedgerSeedError, subprocess.CalledProcessError, OSError) as exc:
        raise Refusal(f"{LEDGER_PATH}: regeneration failed: {exc}") from exc
    expected["source_ref"] = expected["source_resolved_from"] = accepted_ref
    expected["main_source"] = LEDGER_MAIN_SOURCE
    for field in LEDGER_FREE_FIELDS:
        try:
            datetime.fromisoformat(str(head_ledger.pop(field, None)))
        except ValueError:
            errors.append(f"{LEDGER_PATH}: {field} is not an ISO timestamp")
        expected.pop(field)
    if head_ledger != expected:
        errors.append(f"{LEDGER_PATH}: differs from the regenerated candidate ledger")
    return {"source": source, "source_advanced": source != base_source, "count": expected["count"]}


def verify(args: argparse.Namespace, report: dict[str, Any], errors: list[str]) -> None:
    git = Git(Path(args.repo).resolve())
    for label, value in (("base", args.base), ("head", args.head)):
        if not COMMIT_RE.fullmatch(value) or git.commit(value) != value:
            raise Refusal(f"--{label} must be a full lowercase 40-hex commit SHA")
    if not git.is_ancestor(args.base, args.head):
        raise Refusal("base is not an ancestor of head")
    if args.validator_base:
        if not COMMIT_RE.fullmatch(args.validator_base) or git.commit(args.validator_base) != args.validator_base:
            raise Refusal("--validator-base must be a full lowercase 40-hex commit SHA")
        if not git.is_ancestor(args.base, args.validator_base):
            raise Refusal("producer base is not an ancestor of the validator base")
        paths = (BUNDLES_PREFIX, INVENTORY_PATH, COMPLIANCE_PATH, LEDGER_PATH)
        if git.run("diff", "--quiet", args.base, args.validator_base, "--", *paths, check=False).returncode:
            raise Refusal("corpus inputs changed since the producer base; the original metadata cannot be reused")
    accepted_sha = git.commit(args.accepted_ref)
    if args.expect_accepted_source and accepted_sha != args.expect_accepted_source:
        raise Refusal(f"accepted ref resolves to {accepted_sha}, expected {args.expect_accepted_source}")
    report["accepted"] = {"ref": args.accepted_ref, "sha": accepted_sha}

    cells = scan_cells(Path(args.artifacts))
    new_files = collect_new_files(cells, errors)
    if not new_files:
        errors.append("no new seed files: refusing a vacuous pass")
    report["cells"] = {cell.label: cell.reason for cell in sorted(cells, key=lambda item: item.label)}
    report["new_files"] = {path: sha256_hex(data) for path, data in sorted(new_files.items())}
    report["derived"] = check_diff(git, args.base, args.head, new_files, errors)

    check_inventory(
        json_object(git.blob(args.base, INVENTORY_PATH), f"base {INVENTORY_PATH}"),
        json_object(git.blob(args.head, INVENTORY_PATH), f"head {INVENTORY_PATH}"),
        errors,
    )
    new_primaries = {
        path[len(BUNDLES_PREFIX) :] for path in new_files if file_role(path.rpartition("/")[2]) == "primary"
    }
    report["compliance"] = check_compliance(
        json_object(git.blob(args.base, COMPLIANCE_PATH), f"base {COMPLIANCE_PATH}"),
        json_object(git.blob(args.head, COMPLIANCE_PATH), f"head {COMPLIANCE_PATH}"),
        new_primaries,
        errors,
    )
    report["ledger"] = check_ledger(git, args.base, args.head, args.accepted_ref, accepted_sha, errors)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify a scheduled seed-corpus candidate against trusted artifacts.")
    parser.add_argument("--base", required=True, help="Trusted base commit SHA")
    parser.add_argument("--validator-base", help="Current develop commit used to issue the receipt")
    parser.add_argument("--head", required=True, help="Candidate head commit SHA")
    parser.add_argument("--artifacts", required=True, help="Directory of extracted seed-cell--*/ artifacts")
    parser.add_argument("--report", required=True, help="Path of the machine-readable JSON report")
    parser.add_argument("--repo", default=".", help="Trusted checkout holding both commits (default: .)")
    parser.add_argument("--accepted-ref", default="origin/published-results", help="Trusted accepted-results ref")
    parser.add_argument(
        "--expect-accepted-source", default=None, help="Fail unless the accepted ref resolves to this SHA"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    errors: list[str] = []
    report: dict[str, Any] = {"report_version": REPORT_VERSION, "base": args.base, "head": args.head}
    try:
        verify(args, report, errors)
    except (Refusal, OSError, UnicodeDecodeError, KeyError, TypeError, AttributeError, ValueError) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    report["errors"] = sorted(set(errors))
    report["status"] = "fail" if errors else "pass"
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for error in report["errors"]:
        print(f"ERROR {error}", file=sys.stderr)
    print(f"seed intake verification: {report['status']} ({len(report['errors'])} errors) -> {report_path}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
