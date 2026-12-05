#!/usr/bin/env python3

from __future__ import annotations

import argparse
import ast
import csv
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.delta_base import resolve_delta_base

CLI_DESCRIPTION = (
    "Audit skip/xfail markers across the tests/ tree.\n"
    "\n"
    "Walks every .py file under tests/, extracts every ``@pytest.mark.skip``,\n"
    "``@pytest.mark.skipif``, ``@pytest.mark.xfail`` decorator and every inline\n"
    "``pytest.skip(...)`` / ``pytest.xfail(...)`` call, and emits a CSV with:\n"
    "\n"
    "    file, line, marker_type, condition, reason\n"
    "\n"
    "``reason`` is the text of the ``reason=`` keyword if present, otherwise\n"
    "``<none>``. Use ``--missing-only`` to restrict to markers lacking a reason.\n"
    "\n"
    "With ``--base-ref`` the tool instead reports only the skip sites that HEAD adds\n"
    "relative to the merge base (including ``pytest.importorskip`` as a dependency\n"
    "skip) as GitHub warnings and a step-summary table, and always exits 0.\n"
)

DEFAULT_BASE = "origin/develop"
DEPENDENCY_SKIP = "dependency skip"
NO_REASON = "<none>"
REASON_LIMIT = 200
GIT_TIMEOUT_SECONDS = 120

MARKERS = {"skip", "skipif", "xfail"}


def _literal(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return "<unparseable>"


def _extract_reason(call: ast.Call) -> str:
    for kw in call.keywords:
        if kw.arg == "reason":
            return _literal(kw.value)
    return "<none>"


def _extract_condition(call: ast.Call, marker: str) -> str:
    if marker == "skipif" and call.args:
        return _literal(call.args[0])
    if marker in {"skip", "xfail"} and call.args and not any(kw.arg == "reason" for kw in call.keywords):
        return _literal(call.args[0])
    return ""


def _marker_name(func: ast.AST) -> str | None:
    cur = func
    while isinstance(cur, ast.Attribute):
        if cur.attr in MARKERS:
            return cur.attr
        cur = cur.value
    return None


def audit_file(path: Path) -> list[tuple[str, int, str, str, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    rows: list[tuple[str, int, str, str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "mark"
                and node.func.attr in MARKERS
            ):
                marker = node.func.attr
                reason = _extract_reason(node)
                condition = _extract_condition(node, marker)
                rows.append((str(path), node.lineno, f"mark.{marker}", condition, reason))
            elif (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "pytest"
                and node.func.attr in {"skip", "xfail"}
            ):
                marker = node.func.attr
                reason = _extract_reason(node)
                first_arg = _literal(node.args[0]) if node.args else ""
                if reason == "<none>" and first_arg:
                    reason = first_arg
                    first_arg = ""
                rows.append((str(path), node.lineno, f"pytest.{marker}", first_arg, reason))
    return rows


class Site(NamedTuple):
    path: str
    line: int
    scope: str
    kind: str
    source: str
    reason: str

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (self.path, self.scope, self.kind, self.source)

    @property
    def label(self) -> str:
        return DEPENDENCY_SKIP if self.kind == "pytest.importorskip" else self.kind


def _text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return _literal(node)


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _first(call: ast.Call, name: str) -> ast.AST | None:
    keyword = _keyword(call, name)
    if keyword is not None:
        return keyword
    return call.args[0] if call.args else None


def _site_reason(kind: str, call: ast.Call | None) -> str:
    if call is None:
        return NO_REASON
    if kind == "mark.skipif" or kind == "mark.xfail":
        node = _keyword(call, "reason")
    elif kind == "pytest.importorskip":
        module = _first(call, "modname")
        reason = _keyword(call, "reason")
        name = _text(module) if module is not None else NO_REASON
        return f"{name}; reason={_text(reason) if reason is not None else NO_REASON}"
    else:
        node = _first(call, "reason")
    return _text(node) if node is not None else NO_REASON


def _site_kind(func: ast.AST) -> str | None:
    if not isinstance(func, ast.Attribute):
        return None
    owner = func.value
    if func.attr in MARKERS:
        if isinstance(owner, ast.Attribute) and owner.attr == "mark":
            return f"mark.{func.attr}"
        if isinstance(owner, ast.Name) and owner.id == "mark":
            return f"mark.{func.attr}"
    if isinstance(owner, ast.Name) and owner.id == "pytest" and func.attr in {"skip", "xfail", "importorskip"}:
        return f"pytest.{func.attr}"
    return None


class _SiteCollector:
    def __init__(self, path: str) -> None:
        self.path = path
        self.scope: list[str] = []
        self.sites: list[Site] = []
        self.called: set[int] = set()

    def _record(self, node: ast.expr, kind: str, call: ast.Call | None) -> None:
        self.sites.append(
            Site(
                self.path,
                node.lineno,
                ".".join(self.scope) or "<module>",
                kind,
                _literal(node),
                _site_reason(kind, call),
            )
        )

    def walk(self, node: ast.AST) -> None:
        scoped = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        if scoped:
            self.scope.append(node.name)
        if isinstance(node, ast.Call):
            kind = _site_kind(node.func)
            if kind is not None:
                self.called.add(id(node.func))
                self._record(node, kind, node)
        elif isinstance(node, ast.Attribute) and id(node) not in self.called:
            kind = _site_kind(node)
            if kind is not None and kind.startswith("mark."):
                self._record(node, kind, None)
        for child in ast.iter_child_nodes(node):
            self.walk(child)
        if scoped:
            self.scope.pop()


def scan_sites(path: str, source: str) -> list[Site] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    collector = _SiteCollector(path)
    collector.walk(tree)
    return collector.sites


def added_sites(base: Sequence[Site], head: Sequence[Site]) -> list[Site]:
    surplus = Counter(site.identity for site in head) - Counter(site.identity for site in base)
    added: list[Site] = []
    for site in sorted(head, key=lambda item: item.line, reverse=True):
        if surplus[site.identity] > 0:
            surplus[site.identity] -= 1
            added.append(site)
    return sorted(added, key=lambda item: item.line)


class DiffError(Exception):
    pass


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise DiffError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _git_show(root: Path, rev: str, path: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    return result.stdout if result.returncode == 0 else None


def changed_python_files(root: Path, merge_base: str, scope: str) -> list[tuple[str, str | None]]:
    output = _git(root, "diff", "--name-status", "-z", "--diff-filter=AMR", "-M", f"{merge_base}...HEAD", "--", scope)
    tokens = output.split("\0")
    files: list[tuple[str, str | None]] = []
    index = 0
    while index < len(tokens) and tokens[index]:
        status = tokens[index]
        width = 2 if status[0] == "R" else 1
        paths = tokens[index + 1 : index + 1 + width]
        index += 1 + width
        head_path = paths[-1]
        if head_path.endswith(".py"):
            files.append((head_path, None if status == "A" else paths[0]))
    return files


def diff_sites(root: Path, base_ref: str, scope: str, problems: list[str]) -> list[Site]:
    _, merge_base = resolve_delta_base(root, base_ref)
    found: list[Site] = []
    for head_path, base_path in changed_python_files(root, merge_base, scope):
        head_source = _git_show(root, "HEAD", head_path)
        head_sites = scan_sites(head_path, head_source) if head_source is not None else None
        if head_sites is None:
            problems.append(f"{head_path}: cannot parse at HEAD; skipped")
            continue
        base_sites: list[Site] = []
        if base_path is not None:
            base_source = _git_show(root, merge_base, base_path)
            scanned = scan_sites(head_path, base_source) if base_source is not None else None
            if scanned is None:
                problems.append(f"{base_path}: cannot parse at the merge base; skipped")
                continue
            base_sites = scanned
        found.extend(added_sites(base_sites, head_sites))
    return found


def _escape(text: str, *, prop: bool = False) -> str:
    escaped = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        escaped = escaped.replace(":", "%3A").replace(",", "%2C")
    return escaped


def _clip(text: str) -> str:
    return text if len(text) <= REASON_LIMIT else text[: REASON_LIMIT - 3] + "..."


def render_annotations(sites: Sequence[Site], problems: Sequence[str]) -> list[str]:
    lines = [
        f"::warning file={_escape(site.path, prop=True)},line={site.line},"
        f"title={_escape(f'Added {site.label}', prop=True)}::"
        f"{_escape(f'{site.kind} in {site.scope}: {_clip(site.reason)}')}"
        for site in sites
    ]
    lines.extend(f"::warning title=Skip site report incomplete::{_escape(problem)}" for problem in problems)
    return lines


def _cell(text: str) -> str:
    return _clip(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_summary(sites: Sequence[Site], problems: Sequence[str]) -> str:
    lines = [f"## Added skip sites ({len(sites)})", ""]
    if sites:
        lines.extend(["| File | Line | Kind | Scope | Reason |", "| --- | --- | --- | --- | --- |"])
        lines.extend(
            f"| `{_cell(site.path)}` | {site.line} | {site.label} (`{site.kind}`) | `{_cell(site.scope)}` "
            f"| {_cell(site.reason)} |"
            for site in sites
        )
    else:
        lines.append("This pull request adds no pytest skip, skipif, xfail or importorskip site.")
    if problems:
        lines.extend(["", "Report incomplete:", ""])
        lines.extend(f"- {_cell(problem)}" for problem in problems)
    return "\n".join(lines) + "\n"


def run_diff(root: Path, base_ref: str, scope: str, summary_path: str | None) -> int:
    problems: list[str] = []
    sites: list[Site] = []
    try:
        sites = diff_sites(root, base_ref, scope, problems)
    except Exception as error:
        problems.append(f"{type(error).__name__}: {error}")
    for line in render_annotations(sites, problems):
        print(line)
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write(render_summary(sites, problems))
        except OSError as error:
            print(f"::warning title=Skip site report incomplete::{_escape(f'summary not written: {error}')}")
    print(f"audit: {len(sites)} added skip site(s) against {base_ref}", file=sys.stderr)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--root", default="tests", help="Root directory to walk")
    parser.add_argument("--output", default="-", help="CSV output path (- for stdout)")
    parser.add_argument(
        "--missing-only",
        action="store_true",
        help="Only emit rows where reason is missing",
    )
    parser.add_argument(
        "--base-ref",
        nargs="?",
        const="",
        default=None,
        help="Report skip sites added since the merge base with this ref (default: $BASE_REF or origin/develop). "
        "Advisory: always exits 0.",
    )
    parser.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = parser.parse_args()

    if args.base_ref is not None:
        base_ref = args.base_ref or os.environ.get("BASE_REF") or DEFAULT_BASE
        scope = Path(args.root).as_posix()
        return run_diff(Path.cwd(), base_ref, scope, args.summary)

    root = Path(args.root)
    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 2

    all_rows: list[tuple[str, int, str, str, str]] = []
    for py in sorted(root.rglob("*.py")):
        all_rows.extend(audit_file(py))

    if args.missing_only:
        all_rows = [r for r in all_rows if r[4] == "<none>"]

    out = sys.stdout if args.output == "-" else open(args.output, "w", encoding="utf-8", newline="")
    try:
        writer = csv.writer(out)
        writer.writerow(["file", "line", "marker_type", "condition", "reason"])
        writer.writerows(all_rows)
    finally:
        if out is not sys.stdout:
            out.close()

    print(
        f"audit: {len(all_rows)} markers ({'missing reason only' if args.missing_only else 'all'})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
