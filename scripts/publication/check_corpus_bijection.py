#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
_DEFAULT_ARTIFACT = ROOT / "publication/out/site/results/data/results.duckdb"


class BijectionError(RuntimeError):
    pass


def _is_primary_bundle(path: str) -> bool:
    return path.endswith(".json") and not any(path.endswith(sfx) for sfx in IGNORED_SUFFIXES)


def accepted_paths_from_ref(ref: str) -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", ref, "--", CORPUS_PREFIX],
            cwd=ROOT,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise BijectionError(f"git ls-tree failed on ref {ref!r}: {exc.stderr.strip() or exc}") from exc
    paths = sorted(
        p.strip() for p in out.splitlines() if p.strip().startswith(CORPUS_PREFIX) and _is_primary_bundle(p.strip())
    )
    if not paths:
        raise BijectionError(f"accepted ref {ref!r} contains no primary bundles (no vacuous pass)")
    return paths


def bundle_files_in_dir(bundles_dir: Path) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for p in sorted(bundles_dir.rglob("*.json")):
        if not _is_primary_bundle(p.name):
            continue
        if p.name in mapping:
            raise BijectionError(f"duplicate bundle basename in {bundles_dir}: {p.name}")
        mapping[p.name] = p
    return mapping


def load_dispositions(ledger_seed: Path) -> dict[str, str]:
    if not ledger_seed.is_file():
        return {}
    data = json.loads(ledger_seed.read_text(encoding="utf-8"))
    return dict(data.get("dispositions", {}))


def recompute_result_id(bundle_path: Path) -> str:
    from _project.scripts.explorer_pipeline.transformer import BundleTransformer

    return BundleTransformer().result_id_from_bundle(bundle_path)


def recompute_result_id_from_bytes(raw: bytes, *, hint_path: str = "bundle.json") -> str:
    from _project.scripts.explorer_pipeline.transformer import BundleTransformer

    data = json.loads(raw)
    return BundleTransformer().result_id_from_bundle(Path(hint_path), data=data, raw=raw)


def _git_show_bytes(ref: str, path: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            cwd=ROOT,
            check=True,
            capture_output=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise BijectionError(f"git show failed for {ref}:{path}: {stderr or exc}") from exc


def bundle_bytes_for_path(path: str, dir_map: dict[str, Path], ref: str) -> bytes:
    name = Path(path).name
    if name in dir_map:
        return dir_map[name].read_bytes()
    worktree = ROOT / path
    if worktree.is_file():
        return worktree.read_bytes()
    return _git_show_bytes(ref, path)


def _disposition_for_basename(name: str, dispositions: dict[str, str]) -> str | None:
    direct = f"{CORPUS_PREFIX}{name}"
    if direct in dispositions:
        return dispositions[direct]
    for path, disp in dispositions.items():
        if Path(path).name == name:
            return disp
    return None


def read_published_result_ids(artifact_path: Path) -> list[str]:
    try:
        import duckdb

        con = duckdb.connect(str(artifact_path), read_only=True)
        try:
            tables = {t[0] for t in con.execute("SHOW TABLES").fetchall()}
            if "results" in tables:
                return [str(r[0]) for r in con.execute("SELECT result_id FROM results").fetchall()]
        finally:
            con.close()
    except BijectionError:
        raise
    except Exception:
        pass

    try:
        con = sqlite3.connect(str(artifact_path))
        try:
            cur = con.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {t[0] for t in cur.fetchall()}
            if "results" in tables:
                cur.execute("SELECT result_id FROM results")
                return [str(r[0]) for r in cur.fetchall()]
        finally:
            con.close()
    except Exception:
        pass

    raise BijectionError(f"artifact {artifact_path} has no readable 'results' table")


def check_bijection(
    accepted_bundles: list[str],
    published_records: list[str],
    dispositions: dict[str, str] | None = None,
) -> tuple[bool, list[str]]:
    dispositions = dispositions or {}
    published_set = set(published_records)
    unaccounted = sorted(b for b in set(accepted_bundles) if b not in published_set and b not in dispositions)
    errors: list[str] = []
    if unaccounted:
        errors.append(
            f"Zero-skip bijection violation: {len(unaccounted)} accepted entries omitted "
            f"without an explicit disposition: {unaccounted[:5]}"
        )
    return not errors, errors


def check(
    accepted_ref: str,
    bundles_dir: Path,
    artifact: Path | None,
    ledger_seed: Path,
) -> list[str]:
    errors: list[str] = []
    dispositions = load_dispositions(ledger_seed)
    accepted = accepted_paths_from_ref(accepted_ref)
    accepted_names = {Path(p).name for p in accepted}
    accepted_by_name = {Path(p).name: p for p in accepted}
    print(f"Accepted ref {accepted_ref}: {len(accepted)} primary bundle(s)")

    dir_map = bundle_files_in_dir(bundles_dir)
    if not dir_map:
        raise BijectionError(f"--bundles-dir {bundles_dir} contains no primary bundles")

    only_ref = sorted(accepted_names - set(dir_map))
    only_dir = sorted(set(dir_map) - accepted_names)

    unaccounted_only_ref = [name for name in only_ref if dispositions.get(accepted_by_name[name]) != "published_only"]
    unaccounted_only_dir = [
        name for name in only_dir if _disposition_for_basename(name, dispositions) != "legacy_overlay"
    ]
    if unaccounted_only_ref or unaccounted_only_dir:
        errors.append(
            f"bundles-dir vs accepted-ref mismatch: {len(unaccounted_only_ref)} only in ref "
            f"({unaccounted_only_ref[:3]}), {len(unaccounted_only_dir)} only in dir ({unaccounted_only_dir[:3]})"
        )
        return errors

    rid_to_path: dict[str, str] = {}
    for path in accepted:
        name = Path(path).name
        if name not in dir_map:
            continue
        rid = recompute_result_id(dir_map[name])
        if rid in rid_to_path:
            errors.append(f"result_id collision: {rid} <- {rid_to_path[rid]} and {path}")
            continue
        rid_to_path[rid] = path
    if errors:
        return errors

    if artifact is None:
        print("No artifact supplied; path cross-check and result_id derivation passed.")
        return errors
    if not artifact.exists():
        raise BijectionError(f"expected DuckDB artifact not found: {artifact}")

    published = read_published_result_ids(artifact)
    published_set = set(published)
    print(f"Artifact {artifact}: {len(published)} published record(s)")
    if len(published) != len(published_set):
        errors.append(f"artifact contains {len(published) - len(published_set)} duplicate result_id row(s)")

    allowed_missing = {p for p, d in dispositions.items() if d == "published_only"}
    allowed_extra_rids: set[str] = set()
    for path, disp in dispositions.items():
        if disp != "legacy_overlay":
            continue
        try:
            raw = bundle_bytes_for_path(path, dir_map, accepted_ref)
            allowed_extra_rids.add(recompute_result_id_from_bytes(raw, hint_path=path))
        except (BijectionError, OSError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"legacy_overlay result_id unresolved for {path}: {exc}")

    unaccounted_skips = sorted(
        path for rid, path in rid_to_path.items() if rid not in published_set and path not in allowed_missing
    )
    if unaccounted_skips:
        errors.append(
            f"zero-skip violation: {len(unaccounted_skips)} accepted bundle(s) absent from the artifact "
            f"without a published_only disposition: {unaccounted_skips[:5]}"
        )

    accepted_rids = set(rid_to_path)
    unaccounted_extras = sorted(
        rid for rid in published_set if rid not in accepted_rids and rid not in allowed_extra_rids
    )
    if unaccounted_extras:
        errors.append(
            f"untraceable publication: {len(unaccounted_extras)} artifact result_id(s) with no accepted "
            f"bundle and no legacy_overlay disposition: {unaccounted_extras[:5]}"
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check corpus path-to-result-id bijection")
    parser.add_argument("--accepted-ref", default="origin/published-results", help="Git ref for accepted corpus")
    parser.add_argument(
        "--expect-source",
        default=None,
        help="Fail unless --accepted-ref resolves to this immutable commit SHA (moved-mirror guard)",
    )
    parser.add_argument("--artifact", type=Path, default=None, help="DuckDB/SQLite read model to check 1:1")
    parser.add_argument("--require-artifact", action="store_true", help="Fail if --artifact is absent or unreadable")
    parser.add_argument("--bundles-dir", type=Path, default=ROOT / "results-data/bundles")
    parser.add_argument("--ledger-seed", type=Path, default=ROOT / "publication/ledger-seed.json")
    args = parser.parse_args(argv)

    artifact_expected = args.require_artifact or args.artifact is not None
    artifact = args.artifact if args.artifact is not None else _DEFAULT_ARTIFACT

    if args.expect_source is not None:
        try:
            resolved = subprocess.run(
                ["git", "rev-parse", "--verify", f"{args.accepted_ref}^{{commit}}"],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            ).stdout.strip()
        except subprocess.CalledProcessError:
            print(f"❌ Corpus bijection check FAILED: git rev-parse failed on ref {args.accepted_ref!r}")
            return 1
        if resolved != args.expect_source:
            print(
                "❌ Corpus bijection check FAILED: accepted ref "
                f"{args.accepted_ref!r} resolved to {resolved}, expected recorded input "
                f"{args.expect_source}: the accepted ref moved"
            )
            return 1

    try:
        if artifact_expected and not artifact.exists():
            raise BijectionError(f"expected DuckDB artifact not found: {artifact}")
        errors = check(
            accepted_ref=args.accepted_ref,
            bundles_dir=args.bundles_dir,
            artifact=artifact if artifact.exists() else None,
            ledger_seed=args.ledger_seed,
        )
    except BijectionError as exc:
        print(f"❌ Corpus bijection check FAILED: {exc}")
        return 1

    if errors:
        print("❌ Corpus bijection check FAILED:")
        for err in errors:
            print(f"  - {err}")
        return 1

    print("✅ Corpus bijection verified: 1:1 match with zero unapproved skips.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
