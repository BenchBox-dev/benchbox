#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORPUS_PREFIX = "results-data/bundles/"
IGNORED_SUFFIXES = (
    ".manifest.json",
    ".applied.json",
    ".plans.json",
    ".tuning.json",
    ".override.json",
    ".failed.json",
    ".gitkeep",
)
SCHEMA_VERSION = 2


class LedgerSeedError(RuntimeError):
    pass


def _git(args: list[str], repo_root: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        text=True,
        capture_output=True,
    )
    return proc.stdout


def _is_primary_bundle(path: str) -> bool:
    return (
        path.startswith(CORPUS_PREFIX)
        and path.endswith(".json")
        and not any(path.endswith(sfx) for sfx in IGNORED_SUFFIXES)
    )


def resolve_ref(ref: str, repo_root: Path = ROOT) -> str:
    try:
        return _git(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo_root).strip()
    except subprocess.CalledProcessError as exc:
        raise LedgerSeedError(f"git rev-parse failed on ref {ref!r}: {exc.stderr.strip() or exc}") from exc


def list_bundles_at_ref(ref: str, repo_root: Path = ROOT) -> list[str]:
    try:
        out = _git(["ls-tree", "-r", "--name-only", ref, "--", CORPUS_PREFIX], repo_root).strip()
    except subprocess.CalledProcessError as exc:
        raise LedgerSeedError(f"git ls-tree failed on ref {ref!r}: {exc.stderr.strip() or exc}") from exc
    return sorted(p.strip() for p in out.splitlines() if _is_primary_bundle(p.strip()))


def list_bundles_on_worktree(repo_root: Path = ROOT) -> list[str]:
    base = repo_root / CORPUS_PREFIX
    if not base.is_dir():
        return []
    found: list[str] = []
    for p in base.rglob("*.json"):
        rel = p.relative_to(repo_root).as_posix()
        if _is_primary_bundle(rel):
            found.append(rel)
    return sorted(found)


def blob_sha256_at_ref(ref: str, path: str, repo_root: Path = ROOT) -> str:
    return hashlib.sha256(blob_bytes_at_ref(ref, path, repo_root)).hexdigest()


def blob_bytes_at_ref(ref: str, path: str, repo_root: Path = ROOT) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "cat-file", "blob", f"{ref}:{path}"],
            cwd=repo_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise LedgerSeedError(f"git cat-file failed for {ref}:{path}: {stderr or exc}") from exc
    return proc.stdout


def worktree_sha256(path: str, repo_root: Path = ROOT) -> str:
    return hashlib.sha256((repo_root / path).read_bytes()).hexdigest()


def check_expect_source(resolved_sha: str, expect_source: str | None, where: str) -> None:
    if expect_source and resolved_sha != expect_source:
        raise LedgerSeedError(
            f"{where} resolved to {resolved_sha}, expected recorded input {expect_source}: "
            "the accepted ref moved; revalidate freshness through the corpus flow instead of "
            "silently generating from new input"
        )


def materialize_union(
    accepted_ref: str,
    ledger_seed: Path,
    dest: Path,
    repo_root: Path = ROOT,
    expect_source: str | None = None,
) -> int:
    if not ledger_seed.is_file():
        raise LedgerSeedError(f"ledger seed not found: {ledger_seed}")
    seed = json.loads(ledger_seed.read_text(encoding="utf-8"))
    union = seed.get("union") or []
    digests = seed.get("digests") or {}
    if not union:
        raise LedgerSeedError(f"ledger seed {ledger_seed} has an empty union (no vacuous pass)")

    accepted_sha = str(seed.get("source") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", accepted_sha):
        raise LedgerSeedError(
            f"ledger seed {ledger_seed} records no immutable source SHA; regenerate it "
            "with --accepted-ref resolved once, instead of materializing from a moving ref"
        )
    check_expect_source(accepted_sha, expect_source, f"ledger seed {ledger_seed}")
    _ = accepted_ref
    dispositions = seed.get("dispositions") or {}
    main_source = str(seed.get("main_source") or "")
    main_sha = main_source if re.fullmatch(r"[0-9a-f]{40}", main_source) else ""
    dest.mkdir(parents=True, exist_ok=True)
    written = 0
    for path in union:
        expected = digests.get(path)
        if not expected:
            raise LedgerSeedError(f"ledger seed missing digest for {path}")

        worktree_path = repo_root / path
        if worktree_path.is_file() and hashlib.sha256(worktree_path.read_bytes()).hexdigest() == expected:
            data = worktree_path.read_bytes()
        elif dispositions.get(path) == "legacy_overlay" and main_sha:
            data = blob_bytes_at_ref(main_sha, path, repo_root)
        elif dispositions.get(path) == "legacy_overlay":
            raise LedgerSeedError(
                f"mirror-only path {path} differs from the live tree and the seed records "
                "no immutable main SHA; regenerate with --main-ref instead of guessing"
            )
        else:
            data = blob_bytes_at_ref(accepted_sha, path, repo_root)

        actual = hashlib.sha256(data).hexdigest()
        if actual != expected:
            raise LedgerSeedError(f"materialized digest mismatch for {path}: expected {expected}, got {actual}")

        rel = path[len(CORPUS_PREFIX) :] if path.startswith(CORPUS_PREFIX) else Path(path).name
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        written += 1
    return written


def build_seed(
    accepted_ref: str,
    repo_root: Path = ROOT,
    main_ref: str | None = None,
    published_only_override: list[str] | None = None,
    legacy_overlay_override: list[str] | None = None,
    expect_source: str | None = None,
) -> dict:
    accepted_sha = resolve_ref(accepted_ref, repo_root)
    check_expect_source(accepted_sha, expect_source, f"accepted ref {accepted_ref!r}")
    accepted_paths = set(list_bundles_at_ref(accepted_sha, repo_root))

    if main_ref:
        main_sha = resolve_ref(main_ref, repo_root)
        main_paths = set(list_bundles_at_ref(main_sha, repo_root))
        main_source = main_sha
    else:
        main_sha = None
        main_paths = set(list_bundles_on_worktree(repo_root))
        main_source = "working-tree"

    union = sorted(accepted_paths | main_paths)
    if not union:
        raise LedgerSeedError(
            "accepted corpus is empty: neither the accepted ref nor the main corpus "
            "contains a primary bundle (no vacuous pass)"
        )

    published_only = accepted_paths - main_paths
    legacy_overlay = main_paths - accepted_paths

    po_override = set(published_only_override or [])
    lo_override = set(legacy_overlay_override or [])
    for supplied in po_override | lo_override:
        if supplied not in union:
            raise LedgerSeedError(f"disposition override path is not in the corpus union: {supplied}")

    dispositions: dict[str, str] = {}
    digests: dict[str, str] = {}
    for p in union:
        if p in legacy_overlay or p in lo_override:
            dispositions[p] = "legacy_overlay"
        elif p in published_only or p in po_override:
            dispositions[p] = "published_only"
        else:
            dispositions[p] = "accepted"

        if p in accepted_paths:
            digests[p] = blob_sha256_at_ref(accepted_sha, p, repo_root)
        elif main_sha is not None:
            digests[p] = blob_sha256_at_ref(main_sha, p, repo_root)
        else:
            digests[p] = worktree_sha256(p, repo_root)

    bidirectional = not published_only and not legacy_overlay and not po_override and not lo_override

    now = datetime.now(UTC).isoformat()
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now,
        "source": accepted_sha,
        "source_ref": accepted_ref,
        "source_resolved_at": now,
        "source_resolved_from": accepted_ref,
        "main_source": main_source,
        "bidirectional": bidirectional,
        "union": union,
        "dispositions": dispositions,
        "digests": digests,
        "published_only": sorted(published_only | po_override),
        "legacy_overlay": sorted(legacy_overlay | lo_override),
        "count": len(union),
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate set-preserving corpus seed and disposition ledger.")
    parser.add_argument(
        "--accepted-ref",
        default="origin/published-results",
        help="Git ref for accepted published-results (default: origin/published-results)",
    )
    parser.add_argument(
        "--expect-source",
        default=None,
        help=(
            "Fail unless the accepted ref (generate) or the seed's recorded source "
            "(materialize) equals this immutable commit SHA. Pass the recorded seed "
            "SHA to prove a moved mirror cannot change validation of the old snapshot."
        ),
    )
    parser.add_argument(
        "--main-ref",
        default=None,
        help="Git ref for the main-line corpus (default: working tree)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "publication" / "ledger-seed.json",
        help="Output path for the seed JSON (default: publication/ledger-seed.json)",
    )
    parser.add_argument(
        "--ledger-seed",
        type=Path,
        default=ROOT / "publication" / "ledger-seed.json",
        help="Existing seed JSON to materialize from (default: publication/ledger-seed.json)",
    )
    parser.add_argument(
        "--materialize-dest",
        type=Path,
        default=None,
        help="When set, materialize the seed union into this directory and exit",
    )
    parser.add_argument(
        "--published-only",
        nargs="*",
        default=[],
        help="Additional paths to force to the published_only disposition",
    )
    parser.add_argument(
        "--legacy-overlay",
        nargs="*",
        default=[],
        help="Additional paths to force to the legacy_overlay disposition",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Repository root directory",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = args.repo_root.resolve()

    if args.materialize_dest is not None:
        try:
            count = materialize_union(
                accepted_ref=args.accepted_ref,
                ledger_seed=args.ledger_seed,
                dest=args.materialize_dest,
                repo_root=repo_root,
                expect_source=args.expect_source,
            )
        except LedgerSeedError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"Materialized {count} bundle(s) into {args.materialize_dest}")
        return 0

    try:
        seed = build_seed(
            accepted_ref=args.accepted_ref,
            repo_root=repo_root,
            main_ref=args.main_ref,
            published_only_override=args.published_only or None,
            legacy_overlay_override=args.legacy_overlay or None,
            expect_source=args.expect_source,
        )
    except LedgerSeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(seed, indent=2) + "\n", encoding="utf-8")
    print(
        f"Seed written to {args.output} ({seed['count']} paths, "
        f"{len(seed['published_only'])} published_only, {len(seed['legacy_overlay'])} legacy_overlay)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
