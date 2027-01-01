from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeGuard

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

RULE_ASSERTION_FREE = "S1"
RULE_TAUTOLOGY = "S2"
RULE_SWALLOWED = "S3"
RULES = (RULE_ASSERTION_FREE, RULE_TAUTOLOGY, RULE_SWALLOWED)
HELPER_DEPTH = 4

_ASSERTING_CONTEXT_CALLS = {"raises", "warns", "fail", "deprecated_call"}
_ASSERTING_NAME_PREFIXES = ("check", "verify", "validate", "ensure", "expect", "require")
_TEST_PREFIXES = ("test_", "benchmark_")
_COMPARE_IDENTITY_OPS = (ast.Eq, ast.Is, ast.GtE, ast.LtE)
_CATCHES_ASSERTION_ERROR = {"AssertionError", "Exception", "BaseException"}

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
    lowered = name.lower().lstrip("_")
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
        self.tree = tree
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


_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _scope_nodes(body: list[ast.stmt]) -> list[ast.AST]:
    collected: list[ast.AST] = []
    pending_scopes: list[list[ast.stmt]] = [body]
    deferred: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
    loaded: set[str] = set()
    included: set[int] = set()
    while pending_scopes:
        stack: list[ast.AST] = [*reversed(pending_scopes.pop())]
        while stack:
            node = stack.pop()
            if isinstance(node, _NESTED_SCOPES):
                deferred.append(node)
                continue
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Lambda):
                continue
            collected.append(node)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                loaded.add(node.id)
            stack.extend(reversed(list(ast.iter_child_nodes(node))))
        for nested in deferred:
            if nested.name in loaded and id(nested) not in included:
                included.add(id(nested))
                pending_scopes.append(nested.body)
                if isinstance(nested, ast.ClassDef):
                    for member in nested.body:
                        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and id(member) not in included:
                            included.add(id(member))
                            pending_scopes.append(member.body)
    return collected


ClassRef = tuple[_ModuleIndex, ast.ClassDef]
TestNode = tuple[str, FunctionNode, _ModuleIndex, ClassRef | None]


class UsefulnessAnalyzer:
    def __init__(
        self, root: Path, load_tree: TreeLoader = parse_tree, module_exists: Callable[[Path], bool] = Path.is_file
    ) -> None:
        self.root = root
        self._load_tree = load_tree
        self._module_exists = module_exists
        self._indexes: dict[Path, _ModuleIndex | None] = {}
        self._memo: dict[tuple[Path, tuple[Path, str] | None, str, int, int], bool] = {}

    def index(self, path: Path, tree: ast.Module | None = None) -> _ModuleIndex | None:
        if path not in self._indexes:
            loaded = tree if tree is not None else self._load_tree(path)
            self._indexes[path] = _ModuleIndex(path, loaded) if loaded is not None else None
        return self._indexes[path]

    def _resolve_module(self, base: Path) -> Path | None:
        candidate = base if base.is_absolute() else self.root / base
        for path in (candidate.with_suffix(".py"), candidate / "__init__.py"):
            if self._module_exists(path):
                return path
        return None

    def _class_ref(self, index: _ModuleIndex, expr: ast.expr) -> ClassRef | None:
        if not isinstance(expr, ast.Name):
            return None
        if expr.id in index.classes:
            return index, index.classes[expr.id]
        imported = index.imports.get(expr.id)
        if imported is None:
            return None
        module_path = self._resolve_module(imported[0])
        target = self.index(module_path) if module_path is not None else None
        if target is not None and imported[1] in target.classes:
            return target, target.classes[imported[1]]
        return None

    def _bases(self, ref: ClassRef) -> list[ClassRef]:
        index, class_node = ref
        return [base_ref for base in class_node.bases if (base_ref := self._class_ref(index, base)) is not None]

    def _lookup_method(
        self, ref: ClassRef, name: str, seen: set[tuple[Path, str]]
    ) -> tuple[_ModuleIndex, FunctionNode] | None:
        index, class_node = ref
        key = (index.path, class_node.name)
        if key in seen:
            return None
        seen.add(key)
        for child in class_node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == name:
                return index, child
        for base in self._bases(ref):
            found = self._lookup_method(base, name, seen)
            if found is not None:
                return found
        return None

    def _inherited_tests(
        self, ref: ClassRef, taken: set[str], seen: set[tuple[Path, str]]
    ) -> Iterator[tuple[_ModuleIndex, FunctionNode]]:
        for base in self._bases(ref):
            base_index, base_node = base
            key = (base_index.path, base_node.name)
            if key in seen:
                continue
            seen.add(key)
            for child in base_node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name not in taken:
                    taken.add(child.name)
                    if is_test_function(child):
                        yield base_index, child
            yield from self._inherited_tests(base, taken, seen)

    def _class_tests(self, ref: ClassRef, prefix: str, receiver: ClassRef | None = None) -> Iterator[TestNode]:
        index, class_node = ref
        receiver = receiver or ref
        taken: set[str] = set()
        for child in class_node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                taken.add(child.name)
                if is_test_function(child):
                    yield f"{prefix}::{child.name}", child, index, receiver
            elif is_test_class(child):
                yield from self._class_tests((index, child), f"{prefix}::{child.name}")
        for owner, function in self._inherited_tests(ref, taken, {(index.path, class_node.name)}):
            yield f"{prefix}::{function.name}", function, owner, receiver

    def iter_tests(self, index: _ModuleIndex, tree: ast.Module, helper_module: bool = False) -> Iterator[TestNode]:
        for node in tree.body:
            if helper_module:
                if isinstance(node, ast.ClassDef):
                    yield from self._class_tests((index, node), node.name)
            elif is_test_function(node):
                yield node.name, node, index, None
            elif is_test_class(node):
                yield from self._class_tests((index, node), node.name)

    def _callees(
        self, index: _ModuleIndex, receiver: ClassRef | None, call: ast.Call
    ) -> list[tuple[_ModuleIndex, FunctionNode, ClassRef | None]]:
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
        if (
            receiver is not None
            and isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in {"self", "cls"}
        ):
            found = self._lookup_method(receiver, func.attr, set())
            if found is not None:
                return [(found[0], found[1], receiver)]
        return []

    def has_assertion(
        self, index: _ModuleIndex, node: FunctionNode, receiver: ClassRef | None, depth: int = HELPER_DEPTH
    ) -> bool:
        receiver_key = (receiver[0].path, receiver[1].name) if receiver else None
        key = (index.path, receiver_key, node.name, node.lineno, depth)
        if key in self._memo:
            return self._memo[key]
        result = False
        calls: list[ast.Call] = []
        for child in _scope_nodes(node.body):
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
                    self.has_assertion(target, helper, helper_receiver, depth - 1)
                    for target, helper, helper_receiver in self._callees(index, receiver, call)
                ):
                    result = True
                    break
        self._memo[key] = result
        return result

    def _asserts_directly_or_by_helper(self, index: _ModuleIndex, node: ast.AST, receiver: ClassRef | None) -> bool:
        if isinstance(node, ast.Assert) or (isinstance(node, ast.Raise) and _raises_assertion_error(node)):
            return True
        if not isinstance(node, ast.Call):
            return False
        return _is_asserting_call(node) or any(
            self.has_assertion(target, helper, helper_receiver, HELPER_DEPTH - 1)
            for target, helper, helper_receiver in self._callees(index, receiver, node)
        )

    def swallows_every_assertion(
        self, index: _ModuleIndex, node: FunctionNode, receiver: ClassRef | None, depth: int = HELPER_DEPTH
    ) -> bool:
        nodes = _scope_nodes(node.body)
        swallowed: set[int] = set()
        swallowed_by_base_exception: set[int] = set()
        handled: set[int] = set()
        local = {helper.name: helper for helper in _local_helpers(node)}
        for child in nodes:
            if isinstance(child, ast.Try):
                inside = {id(inner) for inner in _same_scope_nodes(child.body)}
                if self._swallows(index, child, receiver, local, _CATCHES_ASSERTION_ERROR):
                    swallowed |= inside
                    handled |= {id(inner) for handler in child.handlers for inner in ast.walk(handler)}
                if self._swallows(index, child, receiver, local, {"BaseException"}):
                    swallowed_by_base_exception |= inside
        if _raises_outside(node, swallowed | handled):
            return False
        for guarded in (swallowed, swallowed_by_base_exception):
            _guard_local_helpers(node, nodes, guarded)
        asserting = [child for child in nodes if self._asserts_directly_or_by_helper(index, child, receiver)]
        return bool(asserting) and all(
            id(child)
            in (swallowed_by_base_exception if self._fails_outside_exception(index, child, receiver) else swallowed)
            or self._helper_swallows(index, child, receiver, depth)
            for child in asserting
        )

    def _helper_swallows(self, index: _ModuleIndex, node: ast.AST, receiver: ClassRef | None, depth: int) -> bool:
        if depth == 0 or not isinstance(node, ast.Call):
            return False
        return any(
            self.swallows_every_assertion(target, helper, helper_receiver, depth - 1)
            for target, helper, helper_receiver in self._callees(index, receiver, node)
        )

    def _fails_outside_exception(
        self, index: _ModuleIndex, node: ast.AST, receiver: ClassRef | None, depth: int = HELPER_DEPTH
    ) -> bool:
        if not isinstance(node, ast.Call):
            return False
        if _call_name(node) in _ASSERTING_CONTEXT_CALLS and not _is_self_call(node):
            return True
        return depth > 0 and any(
            self._fails_outside_exception(target, child, helper_receiver, depth - 1)
            for target, helper, helper_receiver in self._callees(index, receiver, node)
            for child in _scope_nodes(helper.body)
        )

    def _swallows(
        self,
        index: _ModuleIndex,
        node: ast.Try,
        receiver: ClassRef | None,
        local: dict[str, FunctionNode],
        caught: set[str],
    ) -> bool:
        for handler in node.handlers:
            kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
            if any(kind is None or (isinstance(kind, ast.Name) and kind.id in caught) for kind in kinds):
                return not self._can_fail(index, handler.body, receiver, local)
        return False

    def _can_fail(
        self,
        index: _ModuleIndex,
        body: list[ast.stmt],
        receiver: ClassRef | None,
        local: dict[str, FunctionNode],
        depth: int = HELPER_DEPTH,
    ) -> bool:
        nodes = _scope_nodes(body)
        calls = [child for child in nodes if isinstance(child, ast.Call)]
        if any(isinstance(child, ast.Raise) for child in nodes) or any(
            _call_name(call) in _ASSERTING_CONTEXT_CALLS for call in calls
        ):
            return True
        if depth == 0:
            return False
        return any(
            self._can_fail(index, local[call.func.id].body, receiver, local, depth - 1)
            for call in calls
            if isinstance(call.func, ast.Name) and call.func.id in local
        ) or any(
            self._can_fail(target, helper.body, helper_receiver, {}, depth - 1)
            for call in calls
            for target, helper, helper_receiver in self._callees(index, receiver, call)
        )


def _is_self_call(node: ast.Call) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in {"self", "cls"}
    )


def _same_scope_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    stack: list[ast.AST] = [*body]
    while stack:
        node = stack.pop()
        if isinstance(node, _NESTED_SCOPES):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _local_helpers(node: FunctionNode) -> list[FunctionNode]:
    return [
        child
        for child in ast.walk(node)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child is not node
    ]


def _guard_local_helpers(node: FunctionNode, nodes: list[ast.AST], guarded: set[int]) -> None:
    pending = True
    while pending:
        pending = False
        for helper in _local_helpers(node):
            body = {id(child) for child in _same_scope_nodes(helper.body)}
            uses = [
                id(child)
                for child in nodes
                if isinstance(child, ast.Name) and child.id == helper.name and isinstance(child.ctx, ast.Load)
            ]
            if uses and not body <= guarded and guarded.issuperset(uses):
                guarded |= body
                pending = True


def _raises_outside(node: FunctionNode, excluded: set[int]) -> bool:
    return any(isinstance(child, ast.Raise) and id(child) not in excluded for child in _same_scope_nodes(node.body))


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
    asserts = [child.test for child in _scope_nodes(node.body) if isinstance(child, ast.Assert)]
    if not asserts:
        return False
    if any(_strict_tautology(test) for test in asserts):
        return True
    subjects = [_weak_subject(test) for test in asserts]
    return all(subject is not None and _only_binding_is_constructor(node, *subject) for subject in subjects)


def find_violations(
    path: Path, tree: ast.Module, analyzer: UsefulnessAnalyzer, root: Path, helper_module: bool = False
) -> list[tuple[str, str]]:
    index = analyzer.index(path, tree)
    if index is None:
        return []
    relative = path.relative_to(root).as_posix()
    found: list[tuple[str, str]] = []
    for qualname, node, owner, receiver in analyzer.iter_tests(index, tree, helper_module):
        name = f"{relative}::{qualname}"
        if not analyzer.has_assertion(owner, node, receiver):
            found.append((name, RULE_ASSERTION_FREE))
        elif is_tautological(node):
            found.append((name, RULE_TAUTOLOGY))
        elif analyzer.swallows_every_assertion(owner, node, receiver):
            found.append((name, RULE_SWALLOWED))
    return found


RULE_TEXT = {
    RULE_ASSERTION_FREE: "assertion-free test",
    RULE_TAUTOLOGY: "tautological assertion",
    RULE_SWALLOWED: "every assertion is swallowed by an except block",
}
