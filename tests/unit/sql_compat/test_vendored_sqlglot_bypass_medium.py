from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_ROOT = REPO_ROOT / "benchbox"
SCAN_ROOTS = (PACKAGE_ROOT, REPO_ROOT / "scripts", REPO_ROOT / "_project")

VENDOR_PACKAGE = "benchbox._vendor"
VENDORED_SQLGLOT = VENDOR_PACKAGE + ".sqlglot"
FORK_REWRITE_PACKAGE = VENDORED_SQLGLOT + ".benchbox"
ALLOWED_PATHS = ("benchbox/_vendor/", "benchbox/utils/dialect_utils.py")
FORK_REWRITE_ALLOWED_PATHS = ALLOWED_PATHS

KIND_IMPORT = "import"
KIND_CALL = "call"
KIND_GENERATOR = "generator"
KIND_OPTIMIZER = "optimizer"
KIND_DYNAMIC = "dynamic"

CALL_ATTRS_ANY_RECEIVER = frozenset({"transpile", "parse_one"})
CALL_ATTRS_WHEN_CALLED = frozenset({"sql"})
CALL_ATTRS_ON_FORK_MODULE = frozenset({"parse", "tokenize"})
CALL_NAMES_IMPORTED = frozenset({"transpile", "parse_one", "parse", "tokenize"})
GENERATOR_ATTRS_ANY_RECEIVER = frozenset({"generator_class"})
GENERATOR_ATTRS_WHEN_CALLED = frozenset({"generate", "generator"})
GENERATOR_NAMES = frozenset({"Generator", "Dialect", "Dialects", "generator", "generators", "dialects", "transforms"})
OPTIMIZER_NAMES = frozenset({"optimizer", "optimize", "qualify"})
GENERATOR_SEGMENTS = frozenset({"generator", "generators", "dialects", "transforms"})
OPTIMIZER_SEGMENTS = frozenset({"optimizer"})
MODULE_ALIAS_NAMES = frozenset({"exp", "expressions"})
LOADER_NAMES = frozenset({"import_module", "__import__", "spec_from_file_location", "find_spec", "load_module"})
DYNAMIC_MODULE_STRING = re.compile(r"^(benchbox\._vendor(\.[\w]+)*|sqlglot\.benchbox(\.[\w]+)*)$")
DYNAMIC_FRAGMENTS = ("benchbox._vendor", "_vendor.sqlglot", "_vendor/sqlglot", "sqlglot.benchbox")


@dataclass(frozen=True)
class Finding:
    kind: str
    fingerprint: str


def _is_vendored_module(module: str) -> bool:
    return module == VENDORED_SQLGLOT or module.startswith(VENDORED_SQLGLOT + ".")


def _is_vendor_path(module: str) -> bool:
    return module == VENDOR_PACKAGE or module.startswith(VENDOR_PACKAGE + ".")


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


def _shape(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_shape(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return f"{_shape(node.func)}()"
    if isinstance(node, ast.Subscript):
        return f"{_shape(node.value)}[]"
    return "?"


def _segment_kinds(module: str) -> set[str]:
    segments = set(module.removeprefix(VENDORED_SQLGLOT).split("."))
    kinds: set[str] = set()
    if segments & GENERATOR_SEGMENTS:
        kinds.add(KIND_GENERATOR)
    if segments & OPTIMIZER_SEGMENTS:
        kinds.add(KIND_OPTIMIZER)
    return kinds


def _name_kinds(name: str) -> set[str]:
    kinds: set[str] = set()
    if name in GENERATOR_NAMES:
        kinds.add(KIND_GENERATOR)
    if name in OPTIMIZER_NAMES:
        kinds.add(KIND_OPTIMIZER)
    return kinds


def _string_loads_fork(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(DYNAMIC_MODULE_STRING.match(node.value)) or node.value.startswith(DYNAMIC_FRAGMENTS)
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and any(fragment in part.value for fragment in DYNAMIC_FRAGMENTS)
            for part in node.values
        )
    return False


def _call_only_string_loads_fork(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and DYNAMIC_MODULE_STRING.match(node.value):
        return False
    return _string_loads_fork(node)


class _Scanner(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.import_findings: list[Finding] = []
        self.pending: list[tuple[str, str]] = []
        self.module_names: set[str] = set()
        self.imported_call_names: set[str] = set()
        self.uses_fork = False

    def _scope(self) -> str:
        return ".".join(self.scope) or "<module>"

    def _add(self, kind: str, fingerprint: str) -> None:
        self.import_findings.append(Finding(kind, fingerprint))

    def _enter(self, node: ast.AST, name: str) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._enter(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if _is_vendor_path(alias.name):
                self.uses_fork = True
                self.module_names.add(alias.asname or alias.name.split(".")[0])
                self._add(KIND_IMPORT, ast.unparse(ast.Import(names=[alias])))
                for kind in sorted(_segment_kinds(alias.name)):
                    self._add(kind, ast.unparse(ast.Import(names=[alias])))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level == 0 and module == "benchbox":
            for alias in node.names:
                if alias.name == "_vendor":
                    self._record_from_import(node, alias, VENDOR_PACKAGE, self.module_names)
        elif node.level == 0 and _is_vendor_path(module):
            for alias in node.names:
                self._record_from_import(node, alias, module, self.module_names)
        self.generic_visit(node)

    def _record_from_import(self, node: ast.ImportFrom, alias: ast.alias, module: str, module_names: set[str]) -> None:
        self.uses_fork = True
        bound = alias.asname or alias.name
        text = ast.unparse(ast.ImportFrom(module=node.module, names=[alias], level=0))
        self._add(KIND_IMPORT, text)
        if alias.name == "*":
            self._add(KIND_GENERATOR, text)
            self._add(KIND_OPTIMIZER, text)
            return
        kinds = _segment_kinds(module)
        if _is_vendored_module(module):
            kinds |= _name_kinds(alias.name)
            kinds |= _segment_kinds(f"{module}.{alias.name}")
            if alias.name in CALL_NAMES_IMPORTED:
                self.imported_call_names.add(bound)
            if alias.name in MODULE_ALIAS_NAMES:
                module_names.add(bound)
        elif module == VENDOR_PACKAGE and alias.name == "sqlglot" or alias.name == "_vendor":
            module_names.add(bound)
        for kind in sorted(kinds):
            self._add(kind, text)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        dotted = _dotted(node)
        if dotted == VENDOR_PACKAGE:
            self.uses_fork = True
            self._add(KIND_IMPORT, f"{self._scope()}:{dotted}")
        if node.attr in CALL_ATTRS_ANY_RECEIVER:
            self.pending.append((KIND_CALL, f"{self._scope()}:{_shape(node)}"))
        elif node.attr in GENERATOR_ATTRS_ANY_RECEIVER:
            self.pending.append((KIND_GENERATOR, f"{self._scope()}:{_shape(node)}"))
        elif isinstance(node.value, ast.Name):
            self.pending.append(("module-attr", f"{self._scope()}:{node.value.id}.{node.attr}"))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.pending.append(("name", f"{self._scope()}:{node.id}"))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        function_name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        if isinstance(node.func, ast.Attribute):
            fingerprint = f"{self._scope()}:{_shape(node.func)}"
            if function_name in CALL_ATTRS_WHEN_CALLED:
                self.pending.append((KIND_CALL, fingerprint))
            elif function_name in GENERATOR_ATTRS_WHEN_CALLED:
                self.pending.append((KIND_GENERATOR, fingerprint))
        if function_name in LOADER_NAMES and any(_call_only_string_loads_fork(arg) for arg in node.args):
            self.uses_fork = True
            self._add(KIND_DYNAMIC, f"{self._scope()}:{_shape(node.func)}")
        elif (
            function_name == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            attr = node.args[1].value
            fingerprint = f"{self._scope()}:getattr:{attr}"
            if attr in CALL_ATTRS_ANY_RECEIVER | CALL_ATTRS_WHEN_CALLED | CALL_ATTRS_ON_FORK_MODULE:
                self.pending.append((KIND_CALL, fingerprint))
            elif attr in GENERATOR_ATTRS_ANY_RECEIVER | GENERATOR_ATTRS_WHEN_CALLED or attr in GENERATOR_NAMES:
                self.pending.append((KIND_GENERATOR, fingerprint))
            elif attr in OPTIMIZER_NAMES:
                self.pending.append((KIND_OPTIMIZER, fingerprint))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and DYNAMIC_MODULE_STRING.match(node.value):
            self.uses_fork = True
            self._add(KIND_DYNAMIC, f"{self._scope()}:{node.value}")


def _python_files(roots: Sequence[Path], repo_root: Path) -> Iterator[tuple[str, Path]]:
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if any(part.startswith(".") for part in path.relative_to(root).parts):
                continue
            yield path.relative_to(repo_root).as_posix(), path


VENDOR_TOKENS = frozenset({VENDOR_PACKAGE.rsplit(".", 1)[-1], VENDOR_PACKAGE, *DYNAMIC_FRAGMENTS})
FORK_REWRITE_TOKENS = frozenset({FORK_REWRITE_PACKAGE, "sqlglot.benchbox", *VENDOR_TOKENS})


def _read_candidate(path: Path, tokens: frozenset[str] | None) -> str | None:
    text = path.read_text(encoding="utf-8")
    if tokens is not None and not any(token in text for token in tokens):
        return None
    return text


def imports_fork_rewrites(source: str) -> bool:
    tree = ast.parse(source)
    scanner = _Scanner()
    scanner.visit(tree)
    fork_names = scanner.module_names | {VENDORED_SQLGLOT}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(
                alias.name == FORK_REWRITE_PACKAGE or alias.name.startswith(FORK_REWRITE_PACKAGE + ".")
                for alias in node.names
            ):
                return True
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == FORK_REWRITE_PACKAGE or module.startswith(FORK_REWRITE_PACKAGE + "."):
                return True
            if module == VENDORED_SQLGLOT and any(alias.name in ("benchbox", "*") for alias in node.names):
                return True
        elif isinstance(node, ast.Attribute) and node.attr == "benchbox":
            if _dotted(node.value) in fork_names:
                return True
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith((FORK_REWRITE_PACKAGE, "sqlglot.benchbox"))
        ) or (
            isinstance(node, ast.JoinedStr)
            and any(
                isinstance(part, ast.Constant) and isinstance(part.value, str) and FORK_REWRITE_PACKAGE in part.value
                for part in node.values
            )
        ):
            return True
    return False


def scan_fork_rewrite_imports(
    roots: Sequence[Path] = SCAN_ROOTS, repo_root: Path = REPO_ROOT, *, prefilter: bool = True
) -> list[str]:
    offenders: list[str] = []
    for relative, path in _python_files(roots, repo_root):
        if relative.startswith(FORK_REWRITE_ALLOWED_PATHS):
            continue
        text = _read_candidate(path, FORK_REWRITE_TOKENS if prefilter else None)
        if text is not None and imports_fork_rewrites(text):
            offenders.append(relative)
    return offenders


@functools.cache
def _repository_fork_rewrite_scan() -> tuple[str, ...]:
    return tuple(scan_fork_rewrite_imports())


def repository_fork_rewrite_scan() -> list[str]:
    return list(_repository_fork_rewrite_scan())


def test_only_the_wrapper_imports_fork_rewrites():
    offenders = repository_fork_rewrite_scan()
    assert not offenders, (
        f"Fork rewrite functions are imported outside benchbox/utils/dialect_utils.py: {offenders}. "
        "Call apply_rewrite instead."
    )
