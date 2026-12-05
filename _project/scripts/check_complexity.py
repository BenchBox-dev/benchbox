#!/usr/bin/env python3

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, cast

_C901_RE = re.compile(
    r"^(?P<file>[^:]+):(?P<line>\d+):\d+: C901 `(?P<func>[^`]+)` is too complex "
    r"\((?P<score>\d+) > \d+\)$"
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_FOUND_RE = re.compile(r"^Found (?P<count>\d+) errors?\.$")
_SUCCESS_SUMMARY = "All checks passed!"
_EXCLUSION_FIELDS = {"target", "line", "score", "owner", "rationale", "expires"}
_DELTA_ROOTS = ("benchbox/", "scripts/", "_project/scripts/")
_LENGTH_CAP = 100
_ARITY_CAP = 10
_CLICK_DECORATORS = frozenset({"command", "group"})
_CLICK_GROUP_FACTORIES = frozenset({"Group"})
_MCP_DECORATOR = "tool"
_MCP_SERVER_CLASSES = frozenset({"MCPServer", "FastMCP"})


CLI_DESCRIPTION = (
    "Report cyclomatic complexity and govern temporary hard-ceiling exceptions.\n"
    "\n"
    "Ruff's configured C901 rule and this checker are intentionally separate gates:\n"
    "\n"
    "* configured Ruff fails when complexity is greater than 18 in Ruff's configured\n"
    "  file-discovery scope;\n"
    "* this checker scans ``benchbox`` with isolated Ruff, reports scores from 12\n"
    "  through 18, and fails on scores greater than 18 unless an exact, current\n"
    "  exception exists.\n"
    "\n"
    "With --delta-vs REF the checker instead compares Python function body length\n"
    "(cap 100 lines) and declared arity (cap 10) in benchbox/, scripts/ and\n"
    "_project/scripts/ against the merge-base with REF and fails any function over a\n"
    "cap that is new or grew; --no-fail does not apply to that mode.\n"
    "\n"
    "Exception metadata is fail-closed. An entry must pin the target, line, measured\n"
    "score, owner, rationale, and a bounded future expiry date. Exceptions never\n"
    "hide the advisory band and ``--no-fail`` never suppresses metadata errors.\n"
)


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Violation:
    file: str
    line: int
    func: str
    score: int

    @property
    def target(self) -> str:
        return f"{self.file}:{self.func}"


@dataclass(frozen=True)
class Exclusion:
    target: str
    line: int
    score: int
    owner: str
    rationale: str
    expires: date


@dataclass(frozen=True)
class ComplexityPolicy:
    max_complexity: int
    warn_complexity: int
    exclusions: tuple[Exclusion, ...]


@dataclass(frozen=True)
class RuffScan:
    violations: tuple[Violation, ...]
    error: str | None = None


@dataclass
class ModuleSummary:
    module: str
    violations: list[Violation] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.violations)

    @property
    def worst(self) -> int:
        return max((violation.score for violation in self.violations), default=0)

    @property
    def mean(self) -> float:
        if not self.violations:
            return 0.0
        return sum(violation.score for violation in self.violations) / len(self.violations)


def _module_key(filepath: str, source_root: str) -> str:
    parts = filepath.replace("\\", "/").split("/")
    try:
        root_index = parts.index(source_root)
    except ValueError:
        return source_root
    if len(parts) <= root_index + 2:
        return source_root
    return f"{parts[root_index]}/{parts[root_index + 1]}"


def _run_ruff(source_root: str) -> RuffScan:
    command = [
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--isolated",
        "--select",
        "C901",
        "--config",
        "lint.mccabe.max-complexity=1",
        "--output-format",
        "concise",
        source_root,
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode not in {0, 1}:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        return RuffScan(violations=(), error=f"Ruff complexity scan failed: {detail}")

    if result.stderr.strip():
        return RuffScan(
            violations=(),
            error=f"Ruff complexity scan wrote unexpected stderr: {result.stderr.strip()}",
        )

    violations: list[Violation] = []
    found_counts: list[int] = []
    success_summaries = 0
    unexpected: list[str] = []
    for raw_line in result.stdout.splitlines():
        line = _ANSI_RE.sub("", raw_line)
        if not line:
            continue
        match = _C901_RE.match(line)
        if match:
            violations.append(
                Violation(
                    file=match.group("file").replace("\\", "/"),
                    line=int(match.group("line")),
                    func=match.group("func"),
                    score=int(match.group("score")),
                )
            )
            continue
        found_match = _FOUND_RE.match(line)
        if found_match:
            found_counts.append(int(found_match.group("count")))
            continue
        if line == _SUCCESS_SUMMARY:
            success_summaries += 1
            continue
        unexpected.append(line)

    if unexpected:
        sample = "; ".join(unexpected[:3])
        return RuffScan(violations=(), error=f"Ruff complexity scan produced unparseable stdout: {sample}")

    if result.returncode == 0:
        if violations or found_counts or success_summaries > 1:
            return RuffScan(violations=(), error="Ruff complexity scan return-0 output contract mismatch")
        return RuffScan(violations=())

    if success_summaries or len(found_counts) != 1:
        return RuffScan(violations=(), error="Ruff complexity scan return-1 output is missing one Found summary")
    if found_counts[0] != len(violations):
        return RuffScan(
            violations=(),
            error=(f"Ruff complexity scan summary/count mismatch: summary={found_counts[0]}, parsed={len(violations)}"),
        )
    return RuffScan(violations=tuple(violations))


def _load_config(pyproject_path: Path) -> dict[str, Any]:
    if not pyproject_path.exists():
        raise PolicyError(f"authoritative policy file is missing: {pyproject_path}")
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PolicyError(f"cannot read authoritative policy file {pyproject_path}: {exc}") from exc

    tool = data.get("tool")
    if not isinstance(tool, dict):
        raise PolicyError(f"{pyproject_path} is missing table [tool.benchbox.complexity]")
    benchbox = tool.get("benchbox")
    if not isinstance(benchbox, dict):
        raise PolicyError(f"{pyproject_path} is missing table [tool.benchbox.complexity]")
    raw = benchbox.get("complexity")
    if not isinstance(raw, dict):
        raise PolicyError(f"{pyproject_path} must define [tool.benchbox.complexity] as a table")
    return cast(dict[str, Any], raw)


def _positive_int(value: object, *, field_name: str, errors: list[str]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        errors.append(f"{field_name} must be a positive integer")
        return None
    return value


def _parse_exclusions(
    config: dict[str, Any],
    *,
    today: date,
    max_exception_days: int,
) -> tuple[list[Exclusion], list[str]]:
    errors: list[str] = []
    legacy = config.get("exclude_functions")
    if legacy:
        errors.append("legacy exclude_functions is unsupported; use structured exclusions metadata")

    if "exclusions" not in config:
        return [], [*errors, "complexity.exclusions is required (use exclusions = [] when empty)"]
    raw_entries = config["exclusions"]
    if not isinstance(raw_entries, list):
        return [], [*errors, "complexity.exclusions must be an array of tables"]

    exclusions: list[Exclusion] = []
    for index, raw_entry in enumerate(cast(list[object], raw_entries)):
        label = f"complexity.exclusions[{index}]"
        if not isinstance(raw_entry, dict):
            errors.append(f"{label} must be a table")
            continue
        raw = cast(dict[str, object], raw_entry)

        unknown = sorted(set(raw) - _EXCLUSION_FIELDS)
        missing = sorted(_EXCLUSION_FIELDS - set(raw))
        if unknown:
            errors.append(f"{label} has unknown fields: {', '.join(unknown)}")
        if missing:
            errors.append(f"{label} is missing fields: {', '.join(missing)}")
            continue

        target = raw["target"]
        owner = raw["owner"]
        rationale = raw["rationale"]
        expiry_text = raw["expires"]
        line = _positive_int(raw["line"], field_name=f"{label}.line", errors=errors)
        score = _positive_int(raw["score"], field_name=f"{label}.score", errors=errors)
        valid = line is not None and score is not None

        target_text = target.strip().replace("\\", "/") if isinstance(target, str) else ""
        owner_text = owner.strip() if isinstance(owner, str) else ""
        rationale_text = rationale.strip() if isinstance(rationale, str) else ""
        if not target_text or ":" not in target_text:
            errors.append(f"{label}.target must be a non-empty 'path.py:function' string")
            valid = False
        if not owner_text:
            errors.append(f"{label}.owner must be non-empty")
            valid = False
        if not rationale_text:
            errors.append(f"{label}.rationale must be non-empty")
            valid = False

        expiry: date | None = None
        if not isinstance(expiry_text, str):
            errors.append(f"{label}.expires must use YYYY-MM-DD")
            valid = False
        else:
            try:
                expiry = date.fromisoformat(expiry_text)
            except ValueError:
                errors.append(f"{label}.expires must use YYYY-MM-DD")
                valid = False
            else:
                if expiry <= today:
                    errors.append(f"{label} expired on {expiry.isoformat()}")
                    valid = False
                elif (expiry - today).days > max_exception_days:
                    errors.append(
                        f"{label}.expires is {(expiry - today).days} days away; "
                        f"maximum exception lifetime is {max_exception_days} days"
                    )
                    valid = False

        if valid and expiry is not None and line is not None and score is not None:
            exclusions.append(
                Exclusion(
                    target=target_text,
                    line=line,
                    score=score,
                    owner=owner_text,
                    rationale=rationale_text,
                    expires=expiry,
                )
            )

    return exclusions, errors


def _validate_exclusions(
    exclusions: list[Exclusion],
    violations: tuple[Violation, ...],
    *,
    max_complexity: int,
) -> tuple[set[tuple[str, int]], list[str]]:
    errors: list[str] = []
    exempt: set[tuple[str, int]] = set()
    seen: set[tuple[str, int]] = set()

    for exclusion in exclusions:
        pin = (exclusion.target, exclusion.line)
        if pin in seen:
            errors.append(f"duplicate complexity exclusion pin: {exclusion.target}:{exclusion.line}")
            continue
        seen.add(pin)

        matches = [
            violation
            for violation in violations
            if violation.target == exclusion.target and violation.line == exclusion.line
        ]
        if len(matches) != 1:
            same_target = [violation for violation in violations if violation.target == exclusion.target]
            if same_target:
                current = ", ".join(f"line {item.line} score {item.score}" for item in same_target)
                errors.append(
                    f"stale complexity exclusion {exclusion.target}:{exclusion.line}; current target pins: {current}"
                )
            else:
                errors.append(f"stale complexity exclusion {exclusion.target}:{exclusion.line}; target is absent")
            continue

        violation = matches[0]
        if violation.score != exclusion.score:
            errors.append(
                f"drifted complexity exclusion {exclusion.target}:{exclusion.line}; "
                f"pinned score {exclusion.score}, measured {violation.score}"
            )
            continue
        if violation.score <= max_complexity:
            errors.append(
                f"stale complexity exclusion {exclusion.target}:{exclusion.line}; "
                f"score {violation.score} no longer exceeds hard ceiling {max_complexity}"
            )
            continue
        exempt.add(pin)

    return exempt, errors


class DeltaError(RuntimeError):
    pass


@dataclass(frozen=True)
class FunctionMetrics:
    path: str
    qualname: str
    ordinal: int
    line: int
    length: int
    arity: int
    arity_exempt: bool
    fingerprint: str

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.path, self.qualname, self.ordinal)


@dataclass(frozen=True)
class DeltaFailure:
    path: str
    line: int
    qualname: str
    metric: str
    head: int
    base: int | None
    cap: int


@dataclass(frozen=True)
class DeltaResult:
    base_sha: str
    merge_base: str
    measured: int
    failures: tuple[DeltaFailure, ...]


@dataclass(frozen=True)
class _FileChange:
    head_path: str | None
    base_path: str | None


_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)


def _git_text(root: Path, *args: str) -> str:
    result = _git(root, *args)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DeltaError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.decode("utf-8", errors="replace")


def _in_scope(path: str | None) -> bool:
    return path is not None and path.endswith(".py") and path.startswith(_DELTA_ROOTS)


def _end_line(node: ast.stmt) -> int:
    return node.end_lineno if node.end_lineno is not None else node.lineno


def _start_line(node: ast.stmt) -> int:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
    return node.lineno


def _nested_body_lines(statements: list[ast.stmt]) -> set[int]:
    excluded: set[int] = set()
    pending: list[ast.AST] = list(statements)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.ClassDef):
            pending.extend(node.body)
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            first = _start_line(node.body[0])
            if first == node.lineno:
                first += 1
            excluded.update(range(first, _end_line(node.body[-1]) + 1))
            continue
        pending.extend(ast.iter_child_nodes(node))
    return excluded


def _body_length(node: _FunctionNode) -> int:
    first = _start_line(node.body[0])
    last = _end_line(node.body[-1])
    return last - first + 1 - len(_nested_body_lines(node.body))


def _arity(node: _FunctionNode) -> int:
    args = node.args
    declared = len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs)
    return declared + (1 if args.vararg is not None else 0) + (1 if args.kwarg is not None else 0)


@dataclass
class _DecoratorContext:
    modules: set[str] = field(default_factory=set)
    functions: dict[str, str] = field(default_factory=dict)
    groups: set[str] = field(default_factory=set)
    mcp_modules: set[str] = field(default_factory=set)
    mcp_classes: set[str] = field(default_factory=set)
    mcp_servers: set[str] = field(default_factory=set)


def _is_mcp_module(name: str | None) -> bool:
    return name is not None and (name == "mcp" or name.startswith("mcp."))


def _click_imports(tree: ast.Module) -> _DecoratorContext:
    context = _DecoratorContext()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            context.modules.update((alias.asname or alias.name) for alias in node.names if alias.name == "click")
            context.mcp_modules.update(
                alias.asname or alias.name.split(".")[0] for alias in node.names if _is_mcp_module(alias.name)
            )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and _is_mcp_module(node.module):
            context.mcp_classes.update(
                (alias.asname or alias.name) for alias in node.names if alias.name in _MCP_SERVER_CLASSES
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "click" and node.level == 0:
            for alias in node.names:
                if alias.name in _CLICK_DECORATORS or alias.name in _CLICK_GROUP_FACTORIES:
                    context.functions[alias.asname or alias.name] = alias.name
    return context


def _click_name(node: ast.expr, context: _DecoratorContext) -> str | None:
    if isinstance(node, ast.Name):
        return context.functions.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id in context.modules and (node.attr in _CLICK_DECORATORS or node.attr in _CLICK_GROUP_FACTORIES):
            return node.attr
        if node.value.id in context.groups and node.attr in _CLICK_DECORATORS:
            return node.attr
    return None


def _decorator_target(decorator: ast.expr) -> ast.expr:
    return decorator.func if isinstance(decorator, ast.Call) else decorator


def _is_click_entry_decorator(decorator: ast.expr, context: _DecoratorContext) -> bool:
    return _click_name(_decorator_target(decorator), context) in _CLICK_DECORATORS


def _collect_click_groups(tree: ast.Module) -> _DecoratorContext:
    context = _click_imports(tree)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            name: str | None = None
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(_click_name(_decorator_target(item), context) == "group" for item in node.decorator_list):
                    name = node.name
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                if _click_name(node.value.func, context) in {"group", "Group"}:
                    targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
                    name = targets[0] if len(targets) == 1 else None
            if name is not None and name not in context.groups:
                context.groups.add(name)
                changed = True
    _collect_mcp_servers(tree, context)
    return context


def _is_mcp_server_type(node: ast.expr | None, context: _DecoratorContext) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value in context.mcp_classes
    if isinstance(node, ast.Name):
        return node.id in context.mcp_classes
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.attr in _MCP_SERVER_CLASSES and node.value.id in context.mcp_modules
    return False


def _collect_mcp_servers(tree: ast.Module, context: _DecoratorContext) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            context.mcp_servers.update(
                argument.arg for argument in arguments if _is_mcp_server_type(argument.annotation, context)
            )
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _is_mcp_server_type(node.value.func, context):
                context.mcp_servers.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _is_mcp_server_type(node.annotation, context):
                context.mcp_servers.add(node.target.id)


def _is_mcp_tool_decorator(decorator: ast.expr, context: _DecoratorContext) -> bool:
    return (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == _MCP_DECORATOR
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id in context.mcp_servers
    )


def _decorator_exempts_arity(decorator: ast.expr, context: _DecoratorContext) -> bool:
    return _is_click_entry_decorator(decorator, context) or _is_mcp_tool_decorator(decorator, context)


def _fingerprint(node: _FunctionNode) -> str:
    parts = [
        type(node).__name__,
        ast.dump(node.args),
        ast.dump(node.returns) if node.returns is not None else "",
        *(ast.dump(decorator) for decorator in node.decorator_list),
        *(ast.dump(statement) for statement in node.body),
    ]
    return "\x00".join(parts)


def _collect_functions(
    node: ast.AST,
    *,
    context: _DecoratorContext,
    path: str,
    scope: str,
    counts: dict[str, int],
    out: list[FunctionMetrics],
) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = f"{scope}.{child.name}" if scope else child.name
            ordinal = counts.get(qualname, 0)
            counts[qualname] = ordinal + 1
            out.append(
                FunctionMetrics(
                    path=path,
                    qualname=qualname,
                    ordinal=ordinal,
                    line=child.lineno,
                    length=_body_length(child),
                    arity=_arity(child),
                    arity_exempt=any(_decorator_exempts_arity(item, context) for item in child.decorator_list),
                    fingerprint=_fingerprint(child),
                )
            )
            _collect_functions(child, context=context, path=path, scope=f"{qualname}.<locals>", counts=counts, out=out)
        elif isinstance(child, ast.ClassDef):
            qualname = f"{scope}.{child.name}" if scope else child.name
            _collect_functions(child, context=context, path=path, scope=qualname, counts=counts, out=out)
        else:
            _collect_functions(child, context=context, path=path, scope=scope, counts=counts, out=out)


def measure_source(path: str, source: bytes) -> list[FunctionMetrics]:
    tree = ast.parse(source, filename=path)
    out: list[FunctionMetrics] = []
    _collect_functions(tree, context=_collect_click_groups(tree), path=path, scope="", counts={}, out=out)
    return out


def _pr_merge_ref_base(root: Path, base_sha: str) -> str | None:
    parents = _git(root, "rev-list", "--parents", "-n", "1", "HEAD").stdout.decode("utf-8").split()
    if len(parents) != 3:
        return None
    onto = parents[1]
    if _git(root, "merge-base", "--is-ancestor", base_sha, onto).returncode != 0:
        return None
    return onto


def _resolve_merge_base(root: Path, ref: str, *, pr_merge_ref: bool = False) -> tuple[str, str]:
    if not ref.strip():
        raise DeltaError("base ref is empty; pass --delta-vs REF or set BASE_REF")
    resolved = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if resolved.returncode != 0:
        raise DeltaError(f"base ref {ref!r} is not resolvable in this checkout; fetch it or set BASE_REF")
    base_sha = resolved.stdout.decode("utf-8").strip()
    if pr_merge_ref:
        onto = _pr_merge_ref_base(root, base_sha)
        if onto is not None:
            return base_sha, onto
    merged = _git(root, "merge-base", "HEAD", base_sha)
    if merged.returncode != 0 or not merged.stdout.strip():
        raise DeltaError(f"no merge-base between HEAD and {ref!r}; fetch more history (shallow clone?)")
    return base_sha, merged.stdout.decode("utf-8").strip()


def _parse_name_status(raw: str) -> list[_FileChange]:
    tokens = raw.split("\x00")
    changes: list[_FileChange] = []
    index = 0
    while index < len(tokens) and tokens[index]:
        status = tokens[index]
        if status[0] in "RC":
            old, new = tokens[index + 1], tokens[index + 2]
            changes.append(_FileChange(head_path=new, base_path=old if status[0] == "R" else None))
            index += 3
            continue
        path = tokens[index + 1]
        if status[0] == "A":
            changes.append(_FileChange(head_path=path, base_path=None))
        elif status[0] == "D":
            changes.append(_FileChange(head_path=None, base_path=path))
        else:
            changes.append(_FileChange(head_path=path, base_path=path))
        index += 2
    return changes


def _changed_files(root: Path, merge_base: str) -> list[_FileChange]:
    changes = _parse_name_status(_git_text(root, "diff", "-M", "--no-ext-diff", "--name-status", "-z", merge_base))
    seen = {change.head_path for change in changes if change.head_path is not None}
    untracked = _git_text(root, "ls-files", "--others", "--exclude-standard", "-z")
    changes.extend(
        _FileChange(head_path=path, base_path=None) for path in untracked.split("\x00") if path and path not in seen
    )
    return [change for change in changes if _in_scope(change.head_path) or _in_scope(change.base_path)]


def _measure_base(root: Path, merge_base: str, path: str) -> list[FunctionMetrics]:
    result = _git(root, "show", f"{merge_base}:{path}")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DeltaError(f"cannot read {path} at merge-base {merge_base[:12]}: {detail}")
    try:
        return measure_source(path, result.stdout)
    except SyntaxError:
        return []


def _measure_head(root: Path, path: str) -> list[FunctionMetrics]:
    try:
        return measure_source(path, (root / path).read_bytes())
    except OSError as exc:
        raise DeltaError(f"cannot read changed file {path}: {exc}") from exc
    except (SyntaxError, ValueError) as exc:
        raise DeltaError(f"cannot parse changed file {path}: {exc}") from exc


def _exceeds(head: int, base: int | None, cap: int) -> bool:
    return head > cap and (base is None or head > base)


def evaluate_delta(root: Path, ref: str, *, pr_merge_ref: bool = False) -> DeltaResult:
    base_sha, merge_base = _resolve_merge_base(root, ref, pr_merge_ref=pr_merge_ref)
    changes = _changed_files(root, merge_base)

    base_functions: dict[tuple[str, str, int], FunctionMetrics] = {}
    for base_path in sorted({change.base_path for change in changes if _in_scope(change.base_path)}):
        for item in _measure_base(root, merge_base, base_path):
            base_functions[item.key] = item

    head_functions: list[tuple[FunctionMetrics, str | None]] = []
    for change in changes:
        if change.head_path is None or not _in_scope(change.head_path):
            continue
        lookup_path = change.base_path if _in_scope(change.base_path) else None
        head_functions.extend((item, lookup_path) for item in _measure_head(root, change.head_path))

    claimed: set[tuple[str, str, int]] = set()
    matched: dict[int, FunctionMetrics] = {}
    for position, (item, lookup_path) in enumerate(head_functions):
        if lookup_path is None:
            continue
        counterpart = base_functions.get((lookup_path, item.qualname, item.ordinal))
        if counterpart is not None:
            claimed.add(counterpart.key)
            matched[position] = counterpart

    pool: dict[str, list[FunctionMetrics]] = {}
    for key, item in base_functions.items():
        if key not in claimed:
            pool.setdefault(item.fingerprint, []).append(item)
    for position, (item, _lookup_path) in enumerate(head_functions):
        if position in matched:
            continue
        candidates = pool.get(item.fingerprint)
        if candidates:
            matched[position] = candidates.pop(0)

    failures: list[DeltaFailure] = []
    for position, (item, _lookup_path) in enumerate(head_functions):
        counterpart = matched.get(position)
        base_length = counterpart.length if counterpart is not None else None
        base_arity = counterpart.arity if counterpart is not None else None
        if _exceeds(item.length, base_length, _LENGTH_CAP):
            failures.append(
                DeltaFailure(item.path, item.line, item.qualname, "length", item.length, base_length, _LENGTH_CAP)
            )
        if not item.arity_exempt and _exceeds(item.arity, base_arity, _ARITY_CAP):
            failures.append(
                DeltaFailure(item.path, item.line, item.qualname, "arity", item.arity, base_arity, _ARITY_CAP)
            )
    return DeltaResult(
        base_sha=base_sha,
        merge_base=merge_base,
        measured=len(head_functions),
        failures=tuple(failures),
    )


def run_delta(root: Path, ref: str) -> int:
    try:
        result = evaluate_delta(root, ref, pr_merge_ref=os.environ.get("GITHUB_EVENT_NAME") == "pull_request")
    except DeltaError as exc:
        print(f"Complexity delta FAILED: {exc}")
        return 1
    print(f"Complexity delta vs merge-base {result.merge_base[:12]} of {ref} ({result.base_sha[:12]})")
    print(f"  Functions measured in changed files: {result.measured}")
    print(f"  Caps: body length > {_LENGTH_CAP} lines, arity > {_ARITY_CAP} declared parameters")
    if not result.failures:
        print("PASSED: no new or grown function exceeds a cap")
        return 0
    print(f"FAILED: {len(result.failures)} new or grown cap violation(s)")
    for failure in result.failures:
        previous = "new function" if failure.base is None else f"was {failure.base}"
        print(
            f"  {failure.path}:{failure.line} {failure.qualname}: "
            f"{failure.metric} {failure.head} > {failure.cap} ({previous})"
        )
    return 1


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-root", default="benchbox", help="Source root to scan (default: benchbox)")
    parser.add_argument("--max-complexity", type=int, default=None, help="Override the configured hard ceiling")
    parser.add_argument("--warn-complexity", type=int, default=None, help="Override the advisory threshold")
    parser.add_argument("--pyproject", default="pyproject.toml", help="Configuration file (default: pyproject.toml)")
    parser.add_argument("--top", type=int, default=20, help="Show the top N scores (default: 20)")
    parser.add_argument("--no-fail", action="store_true", help="Report hard score failures without failing")
    parser.add_argument(
        "--delta-vs",
        default=None,
        metavar="REF",
        help="Fail new or grown functions over the length/arity caps versus the merge-base with REF",
    )
    return parser.parse_args(argv)


def _resolve_policy(args: argparse.Namespace, *, today: date) -> ComplexityPolicy:
    config = _load_config(Path(args.pyproject))
    errors: list[str] = []
    configured_max = _positive_int(config.get("max_complexity"), field_name="max_complexity", errors=errors)
    configured_warn = _positive_int(config.get("warn_complexity"), field_name="warn_complexity", errors=errors)
    max_exception_days = _positive_int(
        config.get("max_exception_days"),
        field_name="max_exception_days",
        errors=errors,
    )

    max_complexity = configured_max
    if args.max_complexity is not None:
        max_complexity = _positive_int(args.max_complexity, field_name="max_complexity", errors=errors)
    warn_complexity = configured_warn
    if args.warn_complexity is not None:
        warn_complexity = _positive_int(args.warn_complexity, field_name="warn_complexity", errors=errors)
    if max_complexity is not None and warn_complexity is not None and warn_complexity > max_complexity:
        errors.append("warn_complexity must not exceed max_complexity")
    if errors:
        raise PolicyError("\n  - ".join(errors))

    assert max_complexity is not None
    assert warn_complexity is not None
    assert max_exception_days is not None
    exclusions, errors = _parse_exclusions(
        config,
        today=today,
        max_exception_days=max_exception_days,
    )
    if errors:
        raise PolicyError("\n  - ".join(errors))
    return ComplexityPolicy(
        max_complexity=max_complexity,
        warn_complexity=warn_complexity,
        exclusions=tuple(exclusions),
    )


def _status_for(
    violation: Violation,
    *,
    exempt: set[tuple[str, int]],
    policy: ComplexityPolicy,
) -> str:
    if (violation.target, violation.line) in exempt:
        return "EXEMPT"
    if violation.score > policy.max_complexity:
        return "FAIL"
    if violation.score >= policy.warn_complexity:
        return "WARN"
    return ""


def _print_report(
    scan: RuffScan,
    *,
    source_root: str,
    policy: ComplexityPolicy,
    exempt: set[tuple[str, int]],
    top_count: int,
    no_fail: bool,
) -> int:
    modules: dict[str, ModuleSummary] = {}
    for violation in scan.violations:
        module = _module_key(violation.file, source_root)
        modules.setdefault(module, ModuleSummary(module=module)).violations.append(violation)

    warnings = [
        violation for violation in scan.violations if policy.warn_complexity <= violation.score <= policy.max_complexity
    ]
    failures = [
        violation
        for violation in scan.violations
        if violation.score > policy.max_complexity and (violation.target, violation.line) not in exempt
    ]

    print(f"Cyclomatic Complexity Report (advisory >= {policy.warn_complexity}, hard > {policy.max_complexity})")
    print("=" * 72)
    top = sorted(scan.violations, key=lambda violation: violation.score, reverse=True)[:top_count]
    print(f"\nTop {min(top_count, len(top))} most complex functions:")
    function_width = max((len(violation.func) for violation in top), default=0)
    location_width = max((len(f"{violation.file}:{violation.line}") for violation in top), default=0)
    for violation in top:
        location = f"{violation.file}:{violation.line}"
        status = _status_for(violation, exempt=exempt, policy=policy)
        print(f"  {violation.score:>4}  {violation.func:<{function_width}}  {location:<{location_width}}  {status}")

    print("\nPer-module summary:")
    module_width = max((len(summary.module) for summary in modules.values()), default=0)
    print(f"  {'Module':<{module_width}}  {'Count':>5}  {'Worst':>5}  {'Mean':>6}")
    print(f"  {'-' * module_width}  {'-' * 5}  {'-' * 5}  {'-' * 6}")
    for summary in sorted(modules.values(), key=lambda item: item.worst, reverse=True):
        print(f"  {summary.module:<{module_width}}  {summary.count:>5}  {summary.worst:>5}  {summary.mean:>6.1f}")

    print(f"\nTotal functions measured (CC > 1): {len(scan.violations)}")
    print(f"  Advisory ({policy.warn_complexity} <= CC <= {policy.max_complexity}): {len(warnings)}")
    print(f"  Hard failures (CC > {policy.max_complexity}): {len(failures)}")
    print(f"  Current hard exceptions: {len(exempt)}")

    if not failures:
        print(f"\nPASSED: no unexcepted function exceeds hard ceiling {policy.max_complexity}")
        return 0
    print(f"\nFAILED: {len(failures)} function(s) exceed hard ceiling {policy.max_complexity}")
    for violation in sorted(failures, key=lambda item: item.score, reverse=True):
        print(f"  {violation.score:>4}  {violation.func}  ({violation.file}:{violation.line})")
    if no_fail:
        print("(--no-fail suppresses score failures only; metadata policy remains hard)")
        return 0
    return 1


def run(args: argparse.Namespace, *, today: date | None = None) -> int:
    if args.delta_vs is not None:
        return run_delta(Path.cwd(), args.delta_vs)
    try:
        policy = _resolve_policy(args, today=today or date.today())
    except PolicyError as exc:
        print(f"Complexity configuration FAILED:\n  - {exc}")
        return 1

    source_root = Path(args.source_root)
    if not source_root.is_dir():
        print(f"Complexity measurement FAILED: source root is not a directory: {source_root}")
        return 1
    scan = _run_ruff(args.source_root)
    if scan.error:
        print(scan.error)
        return 1
    if not scan.violations:
        print(f"Complexity measurement FAILED: no CC > 1 functions measured under {source_root}")
        return 1

    exempt, errors = _validate_exclusions(
        list(policy.exclusions),
        scan.violations,
        max_complexity=policy.max_complexity,
    )
    if errors:
        print("Complexity exclusion policy FAILED:")
        for error in errors:
            print(f"  - {error}")
        return 1
    return _print_report(
        scan,
        source_root=args.source_root,
        policy=policy,
        exempt=exempt,
        top_count=args.top,
        no_fail=args.no_fail,
    )


def main(argv: list[str] | None = None) -> int:
    return run(parse_args(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())
