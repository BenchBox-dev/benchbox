#!/usr/bin/env python3

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

CHECKOUT_ROOT = Path(__file__).resolve().parents[1]
if str(CHECKOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(CHECKOUT_ROOT))

try:
    from benchbox.validation.bundle import (
        RULES,
        RULES_VERSION,
        ValidationResult,
        changed_companion_rejections,
        discover_bundles,
        export_anonymized_errors,
        find_public_path_leaks,
        format_pr_comment,
        format_summary,
        unsatisfied_override_rules,
        validate_bundles,
        validation_failed,
    )
except ImportError:
    bundle_path = CHECKOUT_ROOT / "benchbox" / "validation" / "bundle.py"
    spec = importlib.util.spec_from_file_location("_benchbox_validation_bundle", bundle_path)
    if spec is None or spec.loader is None:
        raise
    bundle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bundle
    spec.loader.exec_module(bundle)

    RULES = bundle.RULES
    RULES_VERSION = bundle.RULES_VERSION
    ValidationResult = bundle.ValidationResult
    changed_companion_rejections = bundle.changed_companion_rejections
    discover_bundles = bundle.discover_bundles
    export_anonymized_errors = bundle.export_anonymized_errors
    find_public_path_leaks = bundle.find_public_path_leaks
    format_pr_comment = bundle.format_pr_comment
    format_summary = bundle.format_summary
    unsatisfied_override_rules = bundle.unsatisfied_override_rules
    validate_bundles = bundle.validate_bundles
    validation_failed = bundle.validation_failed


__all__ = [
    "ValidationResult",
    "discover_bundles",
    "format_pr_comment",
    "format_summary",
    "main",
    "validate_bundles",
]


_PUBLIC_COMPANION_SUFFIXES = (".plans.json", ".tuning.json", ".applied.json", ".manifest.json", ".override.json")


def _public_json_surfaces(bundle_path: Path) -> list[Path]:
    candidates = [bundle_path]
    try:
        siblings = {path.name.lower(): path for path in bundle_path.parent.iterdir() if path.is_file()}
    except OSError:
        siblings = {}
    for suffix in _PUBLIC_COMPANION_SUFFIXES:
        candidate = siblings.get(f"{bundle_path.stem}{suffix}".lower())
        if candidate is not None:
            candidates.append(candidate)
    legacy_manifest = bundle_path.parent / "submission-manifest.json"
    if legacy_manifest.is_file():
        candidates.append(legacy_manifest)
    return list(dict.fromkeys(candidates))


CORPUS_RELATIVE_ROOT = "results-data/bundles"
MANIFEST_SUFFIX = ".manifest.json"
LEGACY_MANIFEST_NAME = "submission-manifest.json"
_CORPUS_ROOT_PARTS = ("results-data", "bundles")


def _is_corpus_bundle(path: Path) -> bool:
    if path.suffix != ".json":
        return False
    parts = path.parts
    return any(parts[i : i + 2] == _CORPUS_ROOT_PARTS for i in range(len(parts) - 1))


def _append_corpus_anonymized_errors(paths: list[Path], results: list[ValidationResult]) -> None:
    by_path = {Path(result.path): result for result in results}
    for bundle_path in paths:
        if not _is_corpus_bundle(bundle_path):
            continue
        result = by_path.get(bundle_path)
        if result is None:
            continue
        try:
            payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result.error(f"Cannot read corpus bundle {bundle_path.name}: {exc}")
            continue
        for message in export_anonymized_errors(payload):
            result.error(message)


def _append_public_privacy_errors(paths: list[Path], results: list[ValidationResult]) -> None:
    by_path = {Path(result.path): result for result in results}
    for bundle_path in paths:
        result = by_path.get(bundle_path)
        if result is None:
            continue
        for surface in _public_json_surfaces(bundle_path):
            try:
                raw_text = surface.read_text(encoding="utf-8")
            except OSError as exc:
                result.error(f"Cannot read public JSON surface {surface.name}: {exc}")
                continue
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError:
                if surface != bundle_path:
                    result.error(f"Malformed public companion JSON: {surface.name}")
                raw_leaks = sorted(set(find_public_path_leaks(raw_text)))
                if raw_leaks:
                    result.error(f"Public privacy contract rejects private absolute paths in malformed {surface.name}")
                continue
            leaks = sorted(set(find_public_path_leaks(payload)))
            if leaks:
                result.error(
                    f"Public privacy contract rejects private absolute paths in {surface.name} "
                    f"at field(s): {', '.join(leaks)}"
                )


_CORPUS_METADATA_SUFFIXES = (".plans.json", ".tuning.json", ".applied.json", ".manifest.json", ".override.json")
_CORPUS_METADATA_FILENAMES = ("corpus-inventory.json", LEGACY_MANIFEST_NAME)
_CORPUS_NON_DATA_JSON = {
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "tsconfig.json",
    "composer.json",
    "composer.lock",
}


def _is_allowed_corpus_data_name(name: str) -> bool:
    lower = name.lower()
    if lower in _CORPUS_METADATA_FILENAMES or lower.endswith(_CORPUS_METADATA_SUFFIXES):
        return True
    if lower.endswith(".json"):
        return lower not in _CORPUS_NON_DATA_JSON
    return False


def corpus_permit_rejections(changed_paths) -> list[str]:
    rejections: list[str] = []
    for raw in changed_paths:
        path = Path(raw).as_posix().rstrip("/")
        if not path or path == CORPUS_RELATIVE_ROOT:
            continue
        parts = tuple(part for part in Path(path).parts if part)

        if path.startswith("/") or Path(path).is_absolute():
            rejections.append(f"{raw}: absolute paths are not allowed")
            continue
        if any(part == ".." for part in parts):
            rejections.append(f"{raw}: path traversal is not allowed")
            continue

        if parts[: len(_CORPUS_ROOT_PARTS)] != _CORPUS_ROOT_PARTS:
            continue

        fail = None
        if not _is_allowed_corpus_data_name(parts[-1]):
            fail = "only supported corpus data files (.json bundles/companions/manifests) are allowed"
        else:
            name = parts[-1].lower()
            if name.startswith(".") or any(comp.startswith(".") for comp in parts[len(_CORPUS_ROOT_PARTS) : -1]):
                fail = "hidden control directories and files are not allowed in the corpus tree"
        if fail:
            rejections.append(f"{raw}: {fail}")
            continue

        real = Path(path)
        try:
            if real.is_symlink():
                rejections.append(f"{raw}: symlinks are not allowed in the corpus tree")
            elif not real.is_file():
                rejections.append(f"{raw}: not a regular file")
            elif executable_mode(real):
                rejections.append(f"{raw}: executable file is not allowed in the corpus tree")
        except OSError as exc:
            rejections.append(f"{raw}: cannot inspect ({exc})")
    return rejections


def _is_primary_bundle_path(path: str) -> bool:
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    return (
        lower.endswith(".json")
        and not lower.endswith(_CORPUS_METADATA_SUFFIXES)
        and name not in _CORPUS_METADATA_FILENAMES
    )


def _legacy_manifest_references(manifest_path: str, bundle_name: str) -> bool:
    try:
        payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("bundle_file") == bundle_name


def deleted_bundle_companion_rejections(deleted_paths, corpus_paths) -> list[str]:
    companions_by_stem: dict[str, list[str]] = {}
    legacy_by_dir: dict[str, list[str]] = {}
    for path in corpus_paths:
        lower = path.lower()
        for suffix in _PUBLIC_COMPANION_SUFFIXES:
            if lower.endswith(suffix):
                companions_by_stem.setdefault(path[: -len(suffix)], []).append(path)
        directory, _, name = path.rpartition("/")
        if name.lower() == LEGACY_MANIFEST_NAME:
            legacy_by_dir.setdefault(directory.lower(), []).append(path)
    rejections: list[str] = []
    for deleted in deleted_paths:
        if not _is_primary_bundle_path(deleted):
            continue
        for companion in sorted(companions_by_stem.get(deleted[: -len(".json")], [])):
            rejections.append(f"{companion}: deleting {deleted} also requires deleting its same-stem companion")
        directory, _, name = deleted.rpartition("/")
        for legacy in sorted(legacy_by_dir.get(directory.lower(), [])):
            if _legacy_manifest_references(legacy, name):
                rejections.append(
                    f"{legacy}: deleting {deleted} also requires deleting its referencing legacy manifest"
                )
    return rejections


def added_bundle_manifest_rejections(added_paths, corpus_paths) -> list[str]:
    present = set(corpus_paths)
    return [
        f"{added}: a newly added bundle requires its same-stem {added[: -len('.json')]}{MANIFEST_SUFFIX}"
        for added in added_paths
        if _is_primary_bundle_path(added) and f"{added[: -len('.json')]}{MANIFEST_SUFFIX}" not in present
    ]


def executable_mode(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return bool(mode & 0o111)


def _validate_corpus_changed_paths_file(
    corpus_changed_paths_file: Path | None,
) -> int | None:
    if corpus_changed_paths_file is None:
        return None
    if not corpus_changed_paths_file.exists():
        print(
            f"::error::--corpus-changed-paths file missing: {corpus_changed_paths_file}",
            file=sys.stderr,
        )
        return 1
    try:
        lines = [ln.strip() for ln in corpus_changed_paths_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError as exc:
        print(
            f"Error: cannot read --corpus-changed-paths file: {exc}",
            file=sys.stderr,
        )
        return 1
    if not lines:
        return None
    rejected = corpus_permit_rejections(lines)
    if rejected:
        for reason in rejected:
            print(f"ERROR: disallowed corpus path: {reason}", file=sys.stderr)
        return 1
    return None


def _print_rules_version() -> int:
    print(f"rules version: {RULES_VERSION}")
    print("rule | version | severity")
    for rule_id, rule_version, severity in RULES:
        print(f"{rule_id} | {rule_version} | {severity}")
    return 0


class _Args:
    def __init__(self) -> None:
        self.pr_comment_path: Path | None = None
        self.corpus_changed_paths_path: Path | None = None
        self.deleted_corpus_paths_path: Path | None = None
        self.added_corpus_paths_path: Path | None = None
        self.companion_paths_path: Path | None = None
        self.require_manifest = False
        self.allow_partial_validation = False
        self.trust_internal_source = False
        self.positional: list[str] = []


def _parse_args(args: list[str], parsed: _Args) -> int | None:
    i = 0
    while i < len(args):
        if args[i] == "--pr-comment" and i + 1 < len(args):
            parsed.pr_comment_path = Path(args[i + 1])
            i += 2
            continue
        if args[i] == "--corpus-changed-paths" and i + 1 < len(args):
            parsed.corpus_changed_paths_path = Path(args[i + 1])
            i += 2
            continue
        if args[i] == "--deleted-corpus-paths" and i + 1 < len(args):
            parsed.deleted_corpus_paths_path = Path(args[i + 1])
            i += 2
            continue
        if args[i] == "--added-corpus-paths" and i + 1 < len(args):
            parsed.added_corpus_paths_path = Path(args[i + 1])
            i += 2
            continue
        if args[i] == "--companion-paths" and i + 1 < len(args):
            parsed.companion_paths_path = Path(args[i + 1])
            i += 2
            continue
        if args[i] == "--require-manifest":
            parsed.require_manifest = True
            i += 1
            continue
        if args[i] == "--allow-partial-validation":
            parsed.allow_partial_validation = True
            i += 1
            continue
        if args[i] == "--trust-internal-source":
            parsed.trust_internal_source = True
            i += 1
            continue
        if args[i] == "--rules-version":
            return _print_rules_version()
        if args[i].startswith("--"):
            print(f"Error: unrecognized flag: {args[i]}", file=sys.stderr)
            return 2
        parsed.positional.append(args[i])
        i += 1
    return None


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    parsed = _Args()
    decided = _parse_args(args, parsed)
    if decided is not None:
        return decided
    pr_comment_path = parsed.pr_comment_path
    corpus_changed_paths_path = parsed.corpus_changed_paths_path
    deleted_corpus_paths_path = parsed.deleted_corpus_paths_path
    added_corpus_paths_path = parsed.added_corpus_paths_path
    require_manifest = parsed.require_manifest
    allow_partial_validation = parsed.allow_partial_validation
    trust_internal_source = parsed.trust_internal_source
    positional = parsed.positional

    listings = (
        ("--corpus-changed-paths", corpus_changed_paths_path),
        ("--deleted-corpus-paths", deleted_corpus_paths_path),
        ("--added-corpus-paths", added_corpus_paths_path),
        ("--companion-paths", parsed.companion_paths_path),
    )
    if not positional and all(listing is None for _, listing in listings):
        print(
            "Usage: validate_submission.py [--pr-comment <path>] [--require-manifest] "
            "[--allow-partial-validation] [--trust-internal-source] [--corpus-changed-paths <file>] "
            "[--deleted-corpus-paths <file>] [--added-corpus-paths <file>] [--companion-paths <file>] "
            "[--rules-version] <dir-or-files...>",
            file=sys.stderr,
        )
        return 1

    rejected: list[str] = []
    for flag, listing in listings:
        if listing is None:
            continue
        try:
            listed = [line for line in listing.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError as exc:
            print(f"Error: cannot read {flag} file: {exc}", file=sys.stderr)
            return 1
        if flag == "--corpus-changed-paths":
            rejected.extend(corpus_permit_rejections(listed))
            continue
        if flag == "--companion-paths":
            rejected.extend(changed_companion_rejections(listed))
            continue
        corpus_paths = [path.as_posix() for path in Path(CORPUS_RELATIVE_ROOT).rglob("*") if path.is_file()]
        if flag == "--deleted-corpus-paths":
            rejected.extend(deleted_bundle_companion_rejections(listed, corpus_paths))
        else:
            rejected.extend(added_bundle_manifest_rejections(listed, corpus_paths))

    paths: list[Path] = []
    for arg in positional:
        path = Path(arg)
        if path.is_dir():
            paths.extend(discover_bundles(path))
        elif path.is_file():
            paths.append(path)
        else:
            print(f"Warning: {arg} does not exist, skipping", file=sys.stderr)

    results: list[ValidationResult] = []
    if paths:
        results = validate_bundles(
            paths,
            require_manifest=require_manifest,
            allow_partial_validation=allow_partial_validation,
            trust_internal_source=trust_internal_source,
        )
        _append_corpus_anonymized_errors(paths, results)
        _append_public_privacy_errors(paths, results)
    else:
        print("No bundle files found.", file=sys.stderr)

    pending = {} if allow_partial_validation else unsatisfied_override_rules(results)
    for path, rule_ids in sorted(pending.items()):
        print(f"ERROR: {path} requires overrides: {', '.join(sorted(rule_ids))}")
    failed = bool(rejected) or validation_failed(results, strict_overrides=not allow_partial_validation)
    for reason in rejected:
        print(f"ERROR: disallowed corpus path: {reason}")
    print(format_summary(results))

    if pr_comment_path is not None:
        try:
            pr_comment_path.write_text(
                format_pr_comment(results, strict_overrides=not allow_partial_validation),
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"Warning: failed to write PR comment file: {exc}", file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
