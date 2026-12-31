#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import fnmatch
import functools
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

SOURCE_ROOTS = ("benchbox/", "scripts/", "_project/scripts/")
TESTS_ROOT = "tests"
PLATFORMS_ROOT = "benchbox/platforms/"
SMOKE_TESTS_ROOT = "tests/integration/platforms/"
CONFTEST_SUBTREE_LIMIT = 200
PLATFORM_BRANCH = re.compile(
    r"\bsys\.platform\b|\bos\.name\b|\bplatform\.system\(|\bIS_(?:LINUX|MACOS|DARWIN|WINDOWS|POSIX)\b"
)
PATCH_CALLEE = re.compile(r"(^|\.)patch(\.|$)")
REVIEW_CONSUMER_TESTS = (
    "tests/unit/scripts/test_local_review.py",
    "tests/unit/scripts/test_pr_arm.py",
    "tests/unit/scripts/test_pr_landing.py",
    "tests/unit/scripts/test_remote_closeout.py",
    "tests/unit/scripts/test_soundness_merge_digest.py",
    "tests/unit/scripts/test_theseus_lock.py",
    "tests/unit/scripts/test_theseus_prefetch.py",
    "tests/unit/scripts/test_theseus_release_check.py",
    "tests/unit/scripts/test_review_gateway_host.py",
    "tests/integration/review/test_curated_capture_fixtures.py",
    "tests/unit/scripts/test_review_policy_pin.py",
    "tests/unit/scripts/test_soundness_merge_digest_dispatch.py",
    "tests/unit/workflows/test_review_gate_workflow.py",
    "tests/unit/workflows/test_review_workflow.py",
    "tests/unit/workflows/test_review_verdict_workflow.py",
)
WORKFLOW_TESTS_ROOT = "tests/unit/workflows/"
SHIPPED_DOCS_URL_TEST = "tests/unit/cli/test_shipped_docs_urls.py"
SOURCE_GUARD_TESTS: dict[str, tuple[str, ...]] = {
    "README.md": (SHIPPED_DOCS_URL_TEST,),
    "CONTRIBUTING.md": (SHIPPED_DOCS_URL_TEST,),
    "docs/": (SHIPPED_DOCS_URL_TEST,),
    "examples/": (SHIPPED_DOCS_URL_TEST,),
    "docker/velox/README.md": (SHIPPED_DOCS_URL_TEST,),
    "results-data/": (SHIPPED_DOCS_URL_TEST,),
    "quality/docs-ownership.json": (SHIPPED_DOCS_URL_TEST,),
    "benchbox/": (
        "tests/system/test_module_size_thresholds.py",
        "tests/unit/cli/test_output_control_static.py",
        SHIPPED_DOCS_URL_TEST,
        "tests/unit/core/tpcdi/test_tpcdi_no_values_row_source.py",
        "tests/unit/platforms/test_credential_error_messages.py",
    ),
    "benchbox/cli/": ("tests/uat/test_no_cli_surface_drift.py",),
    "benchbox/core/tuning/": (
        "tests/unit/core/tuning/test_capability_registry_parity.py",
        "tests/unit/core/tuning/test_capability_source_drift.py",
        "tests/unit/core/tuning/test_tpc_tuning_template_parity.py",
    ),
    "benchbox/platforms/": ("tests/uat/test_connection_registry_drift.py",),
    "benchbox/platforms/base/": ("tests/integration/platforms/test_local_platforms_smoke.py",),
    "scripts/local_review.py": REVIEW_CONSUMER_TESTS,
    "scripts/theseus_cli.py": REVIEW_CONSUMER_TESTS,
    "scripts/theseus_release_check.py": REVIEW_CONSUMER_TESTS,
    "_project/scripts/theseus_bootstrap.py": REVIEW_CONSUMER_TESTS,
    "_project/scripts/theseus_prefetch.py": REVIEW_CONSUMER_TESTS,
    "_project/scripts/review_gateway_host.sh": REVIEW_CONSUMER_TESTS,
    "_project/scripts/soundness_merge_digest.py": REVIEW_CONSUMER_TESTS,
    "_project/scripts/soundness_manifest.py": REVIEW_CONSUMER_TESTS,
    "_project/scripts/soundness_paths.py": REVIEW_CONSUMER_TESTS,
    "scripts/pr_arm.py": REVIEW_CONSUMER_TESTS,
    "scripts/pr_landing.py": REVIEW_CONSUMER_TESTS,
    "tests/fixtures/review_candidates/": REVIEW_CONSUMER_TESTS,
    ".github/workflows/review-": REVIEW_CONSUMER_TESTS,
    ".github/review": REVIEW_CONSUMER_TESTS,
    ".github/theseus-lock.json": REVIEW_CONSUMER_TESTS,
}
LEDGER_COVERAGE_TEST = "tests/unit/test_ledger_coverage.py"
LEDGER_DOCUMENT = "docs/internal/dev-loop-property-ledger.md"
LEDGER_GOVERNED = re.compile(
    r"\.github/workflows/[^/]+\.yml"
    r"|scripts/[^/]+\.py"
    r"|_project/scripts/.+"
    r"|tests/unit/(?:workflows|scripts|release)/.+"
    r"|tests/unit/test_(?:auto_merge|release)_[^/]*"
    r"|\.pre-commit-config\.yaml"
    rf"|{re.escape(LEDGER_DOCUMENT)}"
)


def _git_lines(repo: Path, *args: str) -> list[str]:
    proc = subprocess.run(
        ["git", *args], cwd=repo, check=True, text=True, encoding="utf-8", capture_output=True, timeout=120
    )
    return [line for line in proc.stdout.splitlines() if line]


def changed_paths(repo: Path, base_ref: str) -> list[str]:
    base = _git_lines(repo, "merge-base", base_ref, "HEAD")[0]
    names = set(_git_lines(repo, "diff", "--name-only", "--no-renames", f"{base}...HEAD"))
    names.update(_git_lines(repo, "diff", "--name-only", "--no-renames", "HEAD"))
    names.update(_git_lines(repo, "ls-files", "--others", "--exclude-standard"))
    return sorted(names)


def changed_python(repo: Path, paths: list[str]) -> list[str]:
    return [path for path in paths if path.endswith(".py") and (repo / path).is_file()]


def _is_test_file(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.parts[:1] == (TESTS_ROOT,) and pure.name.startswith("test_") and pure.suffix == ".py"


def _test_files(repo: Path) -> list[str]:
    return [path.relative_to(repo).as_posix() for path in sorted((repo / TESTS_ROOT).rglob("test_*.py"))]


def _test_index(test_files: list[str]) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for path in test_files:
        index.setdefault(PurePosixPath(path).name, []).append(path)
    return index


def _module_name(path: str) -> str:
    parts = PurePosixPath(path).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports_of(node: ast.Import | ast.ImportFrom, package: tuple[str, ...]) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    prefix = package[: len(package) - node.level + 1] if node.level else ()
    base = ".".join([*prefix, *(node.module.split(".") if node.module else [])])
    return [base, *(f"{base}.{alias.name}" for alias in node.names)]


def _patch_target(node: ast.Call) -> str | None:
    first = node.args[0] if node.args else None
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return None
    callee = ast.unparse(node.func)
    return first.value if PATCH_CALLEE.search(callee) or callee.endswith("setattr") else None


@functools.cache
def _parsed_facts(absolute: str, path: str, size: int, mtime_ns: int) -> tuple[frozenset[str], frozenset[str]]:
    try:
        tree = ast.parse(Path(absolute).read_text(encoding="utf-8"))
    except (SyntaxError, ValueError):
        return frozenset(), frozenset()
    package = PurePosixPath(path).parent.parts
    modules: set[str] = set()
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules.update(_imports_of(node, package))
        elif isinstance(node, ast.Call):
            target = _patch_target(node)
            if target is not None:
                targets.add(target)
    return frozenset(modules), frozenset(targets)


def _file_facts(repo: Path, path: str) -> tuple[frozenset[str], frozenset[str]]:
    absolute = os.path.abspath(repo / path)
    try:
        status = os.stat(absolute)
        return _parsed_facts(absolute, path, status.st_size, status.st_mtime_ns)
    except OSError:
        return frozenset(), frozenset()


def _imported_modules(repo: Path, path: str) -> frozenset[str]:
    return _file_facts(repo, path)[0]


def _patch_targets(repo: Path, path: str) -> frozenset[str]:
    return _file_facts(repo, path)[1]


def _resolve_module(repo: Path, dotted: str) -> str | None:
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        base = "/".join(parts[:end])
        for candidate in (f"{base}.py", f"{base}/__init__.py"):
            if (repo / candidate).is_file():
                return candidate
    return None


def _helper_importers(repo: Path, helpers: list[str], test_files: list[str]) -> set[str]:
    if not helpers:
        return set()
    wanted = {_module_name(helper) for helper in helpers}
    return {
        path
        for path in test_files
        if any(
            module == name or module.startswith(f"{name}.")
            for module in _imported_modules(repo, path)
            for name in wanted
        )
    }


def _source_dependents(repo: Path, sources: list[str], test_files: list[str]) -> set[str]:
    if not sources:
        return set()
    wanted = {_module_name(source) for source in sources}
    hop: dict[str, bool] = {}

    def reaches(module_file: str) -> bool:
        if module_file not in hop:
            hop[module_file] = _module_name(module_file) in wanted or bool(
                _imported_modules(repo, module_file) & wanted
            )
        return hop[module_file]

    selected: set[str] = set()
    for test in test_files:
        if _imported_modules(repo, test) & wanted:
            selected.add(test)
            continue
        for target in _patch_targets(repo, test):
            module_file = _resolve_module(repo, target)
            if module_file is not None and reaches(module_file):
                selected.add(test)
                break
    return selected


def _package_subtree(path: str, test_files: list[str]) -> list[str] | None:
    directory = PurePosixPath(path).parent
    subtree = [test for test in test_files if directory in PurePosixPath(test).parents]
    return subtree if len(subtree) <= CONFTEST_SUBTREE_LIMIT else None


def _smoke_platform(test: str) -> str | None:
    stem = PurePosixPath(test).stem
    if not test.startswith(SMOKE_TESTS_ROOT) or not stem.endswith("_smoke"):
        return None
    return stem.removeprefix("test_").removesuffix("_smoke")


def _platform_smoke_tests(path: str, test_files: list[str]) -> list[str]:
    if not path.startswith(PLATFORMS_ROOT):
        return []
    platform = PurePosixPath(path[len(PLATFORMS_ROOT) :]).parts[0].removesuffix(".py")
    selected = []
    for test in test_files:
        smoke = _smoke_platform(test)
        if smoke and (platform == smoke or platform.startswith(f"{smoke}_") or smoke.startswith(f"{platform}_")):
            selected.append(test)
    return selected


def _guard_tests(path: str, test_files: list[str]) -> list[str]:
    known = set(test_files)
    return [
        test
        for prefix, tests in SOURCE_GUARD_TESTS.items()
        if path.startswith(prefix)
        for test in tests
        if test in known
    ]


def _workflow_reference(path: str) -> re.Pattern[str] | None:
    parts = PurePosixPath(path).parts
    if parts[:2] == (".github", "workflows") and len(parts) > 2:
        needle = parts[-1]
    elif parts[:2] == (".github", "actions") and len(parts) > 2:
        needle = "/".join(parts[:3]) if len(parts) > 3 else path
    else:
        return None
    return re.compile(rf"(?<![\w.-]){re.escape(needle)}(?![\w-]|\.\w)")


def _workflow_tests(repo: Path, path: str, test_files: list[str], texts: dict[str, str]) -> list[str]:
    reference = _workflow_reference(path)
    if reference is None:
        return []
    selected = [test for test in test_files if test.startswith(WORKFLOW_TESTS_ROOT)]
    for test in test_files:
        if test not in texts:
            try:
                texts[test] = (repo / test).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                texts[test] = ""
        if reference.search(texts[test]):
            selected.append(test)
    return selected


SPARSE_CHECKOUT_KEY = re.compile(r"^(?P<indent> *)(?:- )?sparse-checkout:[ \t]*(?P<value>.*)$")


def _sparse_checkout_lists(repo: Path) -> dict[str, set[str]]:
    lists: dict[str, set[str]] = {}
    for workflow in sorted((repo / ".github/workflows").glob("*.y*ml")):
        try:
            lines = workflow.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        listed: set[str] = set()
        for number, line in enumerate(lines):
            match = SPARSE_CHECKOUT_KEY.match(line)
            if match is None:
                continue
            value = match["value"].strip()
            if value[:1] in {"|", ">"}:
                indent = len(match["indent"])
                for entry in lines[number + 1 :]:
                    if entry.strip() and len(entry) - len(entry.lstrip()) <= indent:
                        break
                    listed.add(entry.strip().strip("\"'"))
            elif value:
                listed.add(value.strip("\"'"))
        listed.discard("")
        if listed:
            lists[f".github/workflows/{workflow.name}"] = listed
    return lists


def _sparse_entry_matches(entry: str, path: str) -> bool:
    pattern = entry.lstrip("/")
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if any(char in pattern for char in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern


def _sparse_python_files(repo: Path, entry: str) -> list[str]:
    pattern = entry.lstrip("/")
    if pattern.endswith("/"):
        return [str(item.relative_to(repo)) for item in (repo / pattern).rglob("*.py")]
    if any(char in pattern for char in "*?["):
        return [str(item.relative_to(repo)) for item in repo.glob(pattern) if item.suffix == ".py"]
    return [pattern] if pattern.endswith(".py") else []


def _sparse_checkout_tests(
    repo: Path,
    path: str,
    lists: dict[str, set[str]],
    test_files: list[str],
    texts: dict[str, str],
) -> list[str]:
    pure = PurePosixPath(path)
    dotted = {_module_name(path)} if pure.suffix == ".py" else set()
    selected: list[str] = []
    for workflow, listed in lists.items():
        imported = pure.suffix == ".py" and any(
            _imported_modules(repo, member)
            & (dotted | ({pure.stem} if PurePosixPath(member).parent == pure.parent else set()))
            for entry in listed
            for member in _sparse_python_files(repo, entry)
        )
        if imported or any(_sparse_entry_matches(entry, path) for entry in listed):
            selected.extend(_workflow_tests(repo, workflow, test_files, texts))
    return selected


WORKTREE_TESTS = [
    "tests/integration/worktree/test_worktree_finish_preview.py",
    "tests/integration/worktree/test_worktree_lifecycle_metadata.py",
    "tests/integration/worktree/test_worktree_release_dirty_guard.py",
    "tests/unit/scripts/test_worktree_create_base.py",
    "tests/unit/scripts/test_worktree_create_linked.py",
    "tests/unit/test_agent_write_preflight.py",
]
MAKE_INTERFACE_TESTS = [
    "tests/unit/scripts/test_check_make_targets.py",
    "tests/unit/scripts/test_pr_preflight_base.py",
    "tests/unit/test_standardized_test_commands.py",
]
EXTRA_TEST_MAP: dict[str, list[str]] = {
    "tests/integration/platforms/common.py": ["tests/integration/test_ducklake_integration.py"],
    "scripts/worktree_lifecycle.sh": WORKTREE_TESTS,
    "make/worktrees.mk": [*WORKTREE_TESTS, *MAKE_INTERFACE_TESTS],
    "Makefile": [*WORKTREE_TESTS, *MAKE_INTERFACE_TESTS],
    **{
        f"make/{module}.mk": MAKE_INTERFACE_TESTS
        for module in ("tests", "reports", "oracle", "review", "quality", "build", "pr-landing", "uat")
    },
}

READERS_INDEX = "_project/inert-doc-readers.json"
READERS_INDEX_TEST = "tests/unit/scripts/test_inert_paths.py::test_checked_in_readers_match_the_rebuilt_index"
REFERENCE_GUARDS = ("docs-reference-inventory", "project-references")
OWNERSHIP_GUARD = "docs-ownership"
DOCS_ROOT = "docs/"
OWNERSHIP_PATHS = ("README.md", "quality/docs-ownership.json")


def _load_inert_paths() -> Any:
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from _project.scripts import inert_paths

    return inert_paths


def _doc_readers(repo: Path, inert_paths: Any) -> dict[str, list[str]]:
    readers = inert_paths.load_readers(repo)
    if not readers:
        print(
            f"preflight_targets: {READERS_INDEX} is missing, unreadable or empty; "
            "selecting the reader index check instead of doc reader tests",
            file=sys.stderr,
        )
    return readers


def _reader_tests(repo: Path, paths: list[str], test_files: list[str]) -> set[str]:
    if not paths:
        return set()
    inert_paths = _load_inert_paths()
    known = set(test_files)
    index_check = {READERS_INDEX_TEST} if READERS_INDEX_TEST.split("::", 1)[0] in known else set()
    readers = _doc_readers(repo, inert_paths)
    if not readers:
        return index_check
    selected = {test for path in paths for test in readers.get(path, ()) if test in known}
    scanned = tuple(f"{folder}/" for folder in inert_paths.SCAN_DIRS)
    stale = any(
        path in (READERS_INDEX, ".github/inert-paths.txt", "Makefile")
        or (path.endswith(".py") and path.startswith(scanned))
        or (path.startswith(".github/workflows/") and path.endswith(".yml"))
        or (path.startswith("make/") and path.endswith(".mk"))
        or inert_paths.is_machine_read_doc(path)
        for path in paths
    )
    return selected | index_check if stale else selected


def guards(paths: list[str]) -> list[str]:
    selected: list[str] = []
    if paths:
        selected.extend(REFERENCE_GUARDS)
    if any(path.startswith(DOCS_ROOT) or path in OWNERSHIP_PATHS for path in paths):
        selected.append(OWNERSHIP_GUARD)
    return selected


def _changed_python_including_deleted(paths: list[str]) -> list[str]:
    return [path for path in paths if path.endswith(".py")]


def _typechecked(path: str) -> bool:
    return path.startswith(("benchbox/", "tests/")) and not path.startswith("tests/fixtures/")


def _collectable_module(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.startswith("tests/") and (name.startswith("test_") or name.endswith("_test.py"))


def typecheck_files(repo: Path, paths: list[str]) -> list[str]:
    return [path for path in changed_python(repo, paths) if _typechecked(path)]


def marker_files(repo: Path, paths: list[str]) -> list[str]:
    return [path for path in changed_python(repo, paths) if _collectable_module(path)]


def lint_steps(repo: Path, paths: list[str]) -> list[str]:
    python = _changed_python_including_deleted(paths)
    selected: list[str] = []
    if python:
        selected.append("lint-imports")
    if any(_typechecked(path) for path in python):
        selected.append("typecheck")
    if marker_files(repo, paths):
        selected.append("lint-markers")
    if any(path.startswith("tests/") for path in python):
        selected.append("lint-markers-strategy")
        selected.append("added-test-usefulness")
    return selected


def map_tests(repo: Path, paths: list[str], *, doc_readers: bool = False) -> list[str]:
    test_files = _test_files(repo)
    index = _test_index(test_files)
    selected: set[str] = set()
    helpers: list[str] = []
    sources: list[str] = []
    texts: dict[str, str] = {}
    sparse_lists = _sparse_checkout_lists(repo)
    for path in paths:
        selected.update(_workflow_tests(repo, path, test_files, texts))
        selected.update(_sparse_checkout_tests(repo, path, sparse_lists, test_files, texts))
        selected.update(EXTRA_TEST_MAP.get(path, ()))
        if LEDGER_GOVERNED.fullmatch(path) and LEDGER_COVERAGE_TEST in test_files:
            selected.add(LEDGER_COVERAGE_TEST)
        if not path.endswith(".py"):
            selected.update(_guard_tests(path, test_files))
            continue
        pure = PurePosixPath(path)
        if _is_test_file(path):
            if (repo / path).is_file():
                selected.add(path)
            sibling = str(pure.with_name(f"{pure.stem}_medium.py"))
            if sibling in test_files:
                selected.add(sibling)
        elif pure.parts[:1] == (TESTS_ROOT,):
            if pure.name in {"conftest.py", "__init__.py"}:
                subtree = _package_subtree(path, test_files)
                if subtree is not None:
                    selected.update(subtree)
                    if pure.name == "__init__.py":
                        helpers.append(path)
            else:
                helpers.append(path)
            selected.update(_guard_tests(path, test_files))
        elif path.startswith(SOURCE_ROOTS):
            sources.append(path)
            module = pure.stem
            if module != "__init__":
                selected.update(index.get(f"test_{module}.py", ()))
                selected.update(index.get(f"test_{module}_medium.py", ()))
            selected.update(_platform_smoke_tests(path, test_files))
            selected.update(_guard_tests(path, test_files))
        else:
            selected.update(_guard_tests(path, test_files))
    if doc_readers:
        selected.update(_reader_tests(repo, paths, test_files))
    selected.update(_helper_importers(repo, helpers, test_files))
    selected.update(_source_dependents(repo, sources, test_files))
    return sorted(selected)


def branches_on_platform(repo: Path, paths: list[str]) -> bool:
    for path in paths:
        if not path.endswith(".py") or not (path.startswith(SOURCE_ROOTS) or path.split("/", 1)[0] == TESTS_ROOT):
            continue
        try:
            text = (repo / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if PLATFORM_BRANCH.search(text):
            return True
    return False


def linux_tests(repo: Path, paths: list[str]) -> list[str]:
    return map_tests(repo, paths) if branches_on_platform(repo, paths) else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "kind", choices=("python", "tests", "linux", "guards", "lint", "typecheck-files", "marker-files")
    )
    parser.add_argument("--base-ref", default="origin/develop")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        paths = changed_paths(args.repo_root, args.base_ref)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, IndexError) as exc:
        print(f"preflight_targets: cannot compute changed paths against {args.base_ref}: {exc}", file=sys.stderr)
        return 2
    if args.kind == "python":
        selected = changed_python(args.repo_root, paths)
    elif args.kind == "guards":
        selected = guards(paths)
    elif args.kind == "lint":
        selected = lint_steps(args.repo_root, paths)
    elif args.kind == "typecheck-files":
        selected = typecheck_files(args.repo_root, paths)
    elif args.kind == "marker-files":
        selected = marker_files(args.repo_root, paths)
    elif args.kind == "linux":
        selected = linux_tests(args.repo_root, paths)
    else:
        selected = map_tests(args.repo_root, paths, doc_readers=True)
    for path in selected:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
