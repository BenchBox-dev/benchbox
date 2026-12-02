from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any, TypeGuard

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

RULE_ASSERTION_FREE = "S1"
RULE_TAUTOLOGY = "S2"
RULES = (RULE_ASSERTION_FREE, RULE_TAUTOLOGY)
HELPER_DEPTH = 4
OWNER = "CI maintainer"
REQUIRED_FIELDS = ("name", "rule", "owner", "rationale")
PRE_RULE_INVENTORY_SIZE = 254
INVENTORY_RATIONALE = {
    RULE_ASSERTION_FREE: "assertion-free before the rule; convert to an asserted outcome",
    RULE_TAUTOLOGY: "tautological before the rule; replace with a real assertion",
}

_ASSERTING_CONTEXT_CALLS = {"raises", "warns", "fail", "deprecated_call"}
_ASSERTING_NAME_PREFIXES = ("check", "verify", "validate", "ensure", "expect", "require")
_TEST_PREFIXES = ("test_", "benchmark_")
_COMPARE_IDENTITY_OPS = (ast.Eq, ast.Is, ast.GtE, ast.LtE)

TreeLoader = Callable[[Path], ast.Module | None]


def _is_fixture(node: FunctionNode) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")) == "fixture":
            return True
    return False


def is_test_function(node: ast.AST) -> TypeGuard[FunctionNode]:
    return (
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith(_TEST_PREFIXES)
        and not _is_fixture(node)
    )


def is_test_class(node: ast.AST) -> TypeGuard[ast.ClassDef]:
    return isinstance(node, ast.ClassDef) and (node.name.startswith("Test") or node.name.endswith("Tests"))


def iter_test_functions(tree: ast.Module) -> Iterator[tuple[str, FunctionNode, ast.ClassDef | None]]:
    for node in tree.body:
        if is_test_function(node):
            yield node.name, node, None
        elif is_test_class(node):
            yield from _iter_class_tests(node, node.name)


def _iter_class_tests(class_node: ast.ClassDef, prefix: str) -> Iterator[tuple[str, FunctionNode, ast.ClassDef | None]]:
    for child in class_node.body:
        if is_test_function(child):
            yield f"{prefix}::{child.name}", child, class_node
        elif is_test_class(child):
            yield from _iter_class_tests(child, f"{prefix}::{child.name}")


def parse_tree(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _is_asserting_call(call: ast.Call) -> bool:
    name = _call_name(call)
    lowered = name.lower()
    if "assert" in lowered or any(lowered == p or lowered.startswith(f"{p}_") for p in _ASSERTING_NAME_PREFIXES):
        return True
    if name not in _ASSERTING_CONTEXT_CALLS:
        return False
    func = call.func
    return isinstance(func, ast.Name) or (isinstance(func.value, ast.Name) and func.value.id in {"pytest", "self"})


def _raises_assertion_error(node: ast.Raise) -> bool:
    exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    return isinstance(exc, ast.Name) and exc.id == "AssertionError"


class _ModuleIndex:
    def __init__(self, path: Path, tree: ast.Module) -> None:
        self.path = path
        self.functions: dict[str, FunctionNode] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.imports: dict[str, tuple[Path, str]] = {}
        package = path.parent
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                self.classes[node.name] = node
            elif isinstance(node, ast.ImportFrom):
                target = self._import_base(node, package)
                if target is None:
                    continue
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = (target, alias.name)

    @staticmethod
    def _import_base(node: ast.ImportFrom, package: Path) -> Path | None:
        parts = (node.module or "").split(".") if node.module else []
        if node.level:
            base = package
            for _ in range(node.level - 1):
                base = base.parent
            return base.joinpath(*parts)
        if parts and parts[0] == "tests":
            return Path(*parts)
        return None


class UsefulnessAnalyzer:
    def __init__(self, root: Path, load_tree: TreeLoader = parse_tree) -> None:
        self.root = root
        self._load_tree = load_tree
        self._indexes: dict[Path, _ModuleIndex | None] = {}
        self._memo: dict[tuple[Path, str, int], bool] = {}

    def index(self, path: Path, tree: ast.Module | None = None) -> _ModuleIndex | None:
        if path not in self._indexes:
            loaded = tree if tree is not None else self._load_tree(path)
            self._indexes[path] = _ModuleIndex(path, loaded) if loaded is not None else None
        return self._indexes[path]

    def _resolve_module(self, base: Path) -> Path | None:
        candidate = base if base.is_absolute() else self.root / base
        for path in (candidate.with_suffix(".py"), candidate / "__init__.py"):
            if path.is_file():
                return path
        return None

    def _method(
        self, index: _ModuleIndex, class_node: ast.ClassDef | None, name: str, seen: set[str]
    ) -> FunctionNode | None:
        if class_node is None or class_node.name in seen:
            return None
        seen.add(class_node.name)
        for child in class_node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == name:
                return child
        for base in class_node.bases:
            if isinstance(base, ast.Name) and base.id in index.classes:
                found = self._method(index, index.classes[base.id], name, seen)
                if found is not None:
                    return found
        return None

    def _callees(
        self, index: _ModuleIndex, class_node: ast.ClassDef | None, call: ast.Call
    ) -> list[tuple[_ModuleIndex, FunctionNode, ast.ClassDef | None]]:
        func = call.func
        if isinstance(func, ast.Name):
            if func.id in index.functions:
                return [(index, index.functions[func.id], None)]
            imported = index.imports.get(func.id)
            if imported is None:
                return []
            module_path = self._resolve_module(imported[0])
            target = self.index(module_path) if module_path is not None else None
            if target is not None and imported[1] in target.functions:
                return [(target, target.functions[imported[1]], None)]
            return []
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in {"self", "cls"}:
            method = self._method(index, class_node, func.attr, set())
            if method is not None:
                return [(index, method, class_node)]
        return []

    def has_assertion(
        self, index: _ModuleIndex, node: FunctionNode, class_node: ast.ClassDef | None, depth: int = HELPER_DEPTH
    ) -> bool:
        key = (index.path, f"{class_node.name if class_node else ''}::{node.name}:{node.lineno}", depth)
        if key in self._memo:
            return self._memo[key]
        result = False
        calls: list[ast.Call] = []
        for child in (descendant for statement in node.body for descendant in ast.walk(statement)):
            if isinstance(child, ast.Assert) or (isinstance(child, ast.Raise) and _raises_assertion_error(child)):
                result = True
                break
            if isinstance(child, ast.Call):
                if _is_asserting_call(child):
                    result = True
                    break
                calls.append(child)
        if not result and depth > 0:
            for call in calls:
                if any(
                    self.has_assertion(target, helper, helper_class, depth - 1)
                    for target, helper, helper_class in self._callees(index, class_node, call)
                ):
                    result = True
                    break
        self._memo[key] = result
        return result


def _truthy_literal(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return bool(node.elts)
    if isinstance(node, ast.Dict):
        return bool(node.keys)
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(part, ast.Constant) and part.value for part in node.values)
    return False


def _has_call(node: ast.AST) -> bool:
    return any(isinstance(child, ast.Call) for child in ast.walk(node))


def _is_constructor_call(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return bool(name) and name[0].isupper()


def _is_isinstance_call(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "isinstance"
        and len(node.args) == 2
        and not node.keywords
    )


def _strict_tautology(test: ast.expr) -> bool:
    if _truthy_literal(test):
        return True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(_truthy_literal(value) for value in test.values)
    if _is_isinstance_call(test):
        subject, cls = test.args
        return _is_constructor_call(subject) and ast.dump(subject.func) == ast.dump(cls)
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        op, left, right = test.ops[0], test.left, test.comparators[0]
        if isinstance(op, _COMPARE_IDENTITY_OPS) and not _has_call(left) and ast.dump(left) == ast.dump(right):
            return True
        if (
            isinstance(op, ast.GtE)
            and isinstance(left, ast.Call)
            and _call_name(left) == "len"
            and isinstance(right, ast.Constant)
            and right.value == 0
        ):
            return True
        if isinstance(op, ast.IsNot) and _is_constructor_call(left):
            return isinstance(right, ast.Constant) and right.value is None
    return False


def _weak_subject(test: ast.expr) -> tuple[str, ast.expr | None] | None:
    if isinstance(test, ast.Name):
        return test.id, None
    if _is_isinstance_call(test) and isinstance(test.args[0], ast.Name):
        return test.args[0].id, test.args[1]
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.IsNot)
        and isinstance(test.left, ast.Name)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    ):
        return test.left.id, None
    return None


def _only_binding_is_constructor(node: FunctionNode, name: str, cls: ast.expr | None) -> bool:
    parameters = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg]
    if any(parameter is not None and parameter.arg == name for parameter in parameters):
        return False
    stores = [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and child.id == name and isinstance(child.ctx, (ast.Store, ast.Del))
    ]
    if len(stores) != 1:
        return False
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Assign)
            and len(child.targets) == 1
            and isinstance(child.targets[0], ast.Name)
            and child.targets[0].id == name
        ):
            if not _is_constructor_call(child.value):
                return False
            return cls is None or ast.dump(child.value.func) == ast.dump(cls)
    return False


def is_tautological(node: FunctionNode) -> bool:
    asserts = [child.test for child in ast.walk(node) if isinstance(child, ast.Assert)]
    if not asserts:
        return False
    if any(_strict_tautology(test) for test in asserts):
        return True
    subjects = [_weak_subject(test) for test in asserts]
    return all(subject is not None and _only_binding_is_constructor(node, *subject) for subject in subjects)


def find_violations(path: Path, tree: ast.Module, analyzer: UsefulnessAnalyzer, root: Path) -> list[tuple[str, str]]:
    index = analyzer.index(path, tree)
    if index is None:
        return []
    relative = path.relative_to(root).as_posix()
    found: list[tuple[str, str]] = []
    for qualname, node, class_node in iter_test_functions(tree):
        name = f"{relative}::{qualname}"
        if not analyzer.has_assertion(index, node, class_node):
            found.append((name, RULE_ASSERTION_FREE))
        elif is_tautological(node):
            found.append((name, RULE_TAUTOLOGY))
    return found


def allowlist_errors(found: set[tuple[str, str]], entries: list[dict[str, Any]], today: date, where: str) -> list[str]:
    errors: list[str] = []
    registered = {(entry.get("name", ""), entry.get("rule", "")) for entry in entries}
    for name, rule in sorted(found - registered):
        errors.append(
            f"{name} violates {rule} ({_RULE_TEXT[rule]}) and is not registered in {where}; "
            "fix the test, or add an entry with owner, rationale and expiry"
        )
    for name, rule in sorted(registered - found):
        errors.append(f"{where} lists {name} for {rule} but it no longer violates; remove the entry")
    for entry in entries:
        name = entry.get("name", "<unnamed>")
        missing = [field for field in REQUIRED_FIELDS if not str(entry.get(field, "")).strip()]
        if missing:
            errors.append(f"{where} entry {name} is missing {', '.join(missing)}")
            continue
        if entry["rule"] not in RULES:
            errors.append(f"{where} entry {name} rule must be one of {', '.join(RULES)}")
            continue
        if entry["owner"] != OWNER:
            errors.append(f"{where} entry {name} owner must be {OWNER!r}")
        expiry = str(entry.get("expiry", "")).strip()
        if not expiry:
            if entry["rationale"] != INVENTORY_RATIONALE[entry["rule"]]:
                errors.append(
                    f"{where} entry {name} needs an expiry; only the pre-rule inventory may omit it "
                    f"and it uses the rationale {INVENTORY_RATIONALE[entry['rule']]!r}"
                )
        elif date.fromisoformat(expiry) < today:
            errors.append(f"{where} entry {name} expired on {expiry}; fix the test or set a new expiry")
    return errors


def inventory_size_errors(
    entries: list[dict[str, Any]], where: str, expected: int = PRE_RULE_INVENTORY_SIZE
) -> list[str]:
    inventory = sum(1 for entry in entries if not str(entry.get("expiry", "")).strip())
    if inventory == expected:
        return []
    return [
        f"{where} has {inventory} entries without an expiry but the pre-rule inventory size is {expected}; "
        "the inventory only shrinks, so lower PRE_RULE_INVENTORY_SIZE when you fix an entry, "
        "and give every new entry an expiry"
    ]


_RULE_TEXT = {
    RULE_ASSERTION_FREE: "assertion-free test",
    RULE_TAUTOLOGY: "tautological assertion",
}
