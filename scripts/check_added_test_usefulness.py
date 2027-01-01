from __future__ import annotations

import argparse
import ast
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.delta_base import DeltaBaseError, resolve_delta_base

_POLICY_PATH = REPO_ROOT / "tests" / "usefulness_policy.py"
_spec = importlib.util.spec_from_file_location("usefulness_policy", _POLICY_PATH)
assert _spec is not None and _spec.loader is not None
policy = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = policy
_spec.loader.exec_module(policy)

DEFAULT_BASE = "origin/develop"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, encoding="utf-8", errors="replace", check=False
    )
    if result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _is_test_module(path: str) -> bool:
    parts = Path(path).parts
    name = parts[-1] if parts else ""
    return (
        bool(parts)
        and parts[0] == "tests"
        and name.endswith(".py")
        and (name.startswith("test_") or name.endswith("_test.py"))
    )


def _is_tests_python(path: str) -> bool:
    parts = Path(path).parts
    return len(parts) > 1 and parts[0] == "tests" and parts[-1].endswith(".py")


def changed_test_modules(root: Path, merge_base: str) -> list[tuple[str, str | None]]:
    output = _git(root, "diff", "--name-status", "--diff-filter=AMR", "-M", f"{merge_base}...HEAD", "--", "tests")
    modules: list[tuple[str, str | None]] = []
    for line in output.splitlines():
        fields = line.split("\t")
        status, paths = fields[0], fields[1:]
        head_path = paths[-1]
        if not _is_tests_python(head_path):
            continue
        base_path = None if status == "A" else paths[0]
        modules.append((head_path, base_path))
    return modules


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def _git_show(root: Path, merge_base: str, relative: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"{merge_base}:{relative}"],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _git_exists(root: Path, merge_base: str, relative: str) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{merge_base}:{relative}"], cwd=root, capture_output=True, check=False
    )
    return result.returncode == 0


def _base_analyzer(root: Path, merge_base: str) -> Any:
    def relative(path: Path) -> str:
        return path.relative_to(root).as_posix()

    def load_tree(path: Path) -> ast.Module | None:
        source = _git_show(root, merge_base, relative(path))
        return _parse(source) if source is not None else None

    def module_exists(path: Path) -> bool:
        return _git_exists(root, merge_base, relative(path))

    return policy.UsefulnessAnalyzer(root, load_tree, module_exists)


def _base_violations(root: Path, base_analyzer: Any, base_path: str | None) -> set[tuple[str, str]]:
    if base_path is None:
        return set()
    base_file = root / base_path
    base_index = base_analyzer.index(base_file)
    if base_index is None:
        return set()
    base_helper_module = not _is_test_module(base_path)
    return {
        (name.split("::", 1)[1], rule)
        for name, rule in policy.find_violations(base_file, base_index.tree, base_analyzer, root, base_helper_module)
    }


def added_violations(root: Path, base_ref: str) -> list[tuple[str, str]]:
    try:
        _, merge_base = resolve_delta_base(root, base_ref)
    except DeltaBaseError as exc:
        raise SystemExit(str(exc)) from exc
    head_analyzer = policy.UsefulnessAnalyzer(root)
    base_analyzer = _base_analyzer(root, merge_base)
    found: list[tuple[str, str]] = []
    for head_path, base_path in changed_test_modules(root, merge_base):
        file = root / head_path
        head_tree = _parse(file.read_text(encoding="utf-8")) if file.is_file() else None
        if head_tree is None:
            continue
        helper_module = not _is_test_module(head_path)
        existing_violations = _base_violations(root, base_analyzer, base_path)
        for name, rule in policy.find_violations(file, head_tree, head_analyzer, root, helper_module):
            if (name.split("::", 1)[1], rule) not in existing_violations:
                found.append((name, rule))
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Flag added or modified test functions that introduce assertion-free, tautological or swallowed assertions."
    )
    parser.add_argument("--base-ref", default=os.environ.get("BASE_REF") or DEFAULT_BASE)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    violations = added_violations(args.root, args.base_ref)
    for name, rule in violations:
        print(f"{name}: {rule} {policy.RULE_TEXT[rule]}")
    if violations:
        print(
            f"{len(violations)} added or modified test(s) fail the usefulness rule against {args.base_ref}; "
            "assert an outcome in each (see tests/README.md, Assertion Usefulness Rule)",
            file=sys.stderr,
        )
        return 1
    print(
        f"No added or modified test introduces an assertion-free, tautological or swallowed assertion against {args.base_ref}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
