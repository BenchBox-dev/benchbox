from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results import corpus_rule

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = REPO_ROOT / "quality" / "corpus-rule-allowlist.json"
MAX_ALLOWLIST_ENTRIES = 15

STORED_FIELDS = frozenset({"compliance_class", "conformance_class", "complianceClass", "conformanceClass"})
SUPPRESSED_FIELD = "suppressed"
TPC_METRICS_RE = re.compile(r"tpc_?metrics", re.IGNORECASE)
CONTEXT_RE = re.compile(r"class|lane", re.IGNORECASE)
RULE_CONSTANT_PREFIXES = ("CLASS_", "LANE_")
RULE_VALUES = frozenset(
    value
    for name, value in vars(corpus_rule).items()
    if name.startswith(RULE_CONSTANT_PREFIXES) and isinstance(value, str)
)
STRING_NORMALIZERS = frozenset({"lower", "upper", "casefold", "strip"})
STRING_TESTS = frozenset({"startswith", "endswith"})
DISTINCT_VALUES = frozenset(value for value in RULE_VALUES if "_" in value)
SHARED_VALUES = RULE_VALUES - DISTINCT_VALUES

ALLOWED_PATHS = frozenset(
    {
        "benchbox/core/results/corpus_rule.py",
        "_project/scripts/explorer_pipeline/corpus_outcome.py",
        "scripts/publication/check_explorer_compat.py",
    }
)
ALLOWED_PREFIXES = ("docs/", "tests/")
RANKING_PATHS = frozenset(
    {
        "benchbox/core/results/corpus_rule.py",
        "benchbox/core/results/corpus_score.py",
        "_project/scripts/explorer_pipeline/corpus_outcome.py",
        "_project/scripts/explorer_pipeline/medians.py",
        "_project/scripts/explorer_pipeline/models.py",
        "_project/scripts/explorer_pipeline/pipeline.py",
        "_project/scripts/explorer_pipeline/ranking.py",
    }
)
RANKING_KEY_CLASS = "CohortKey"
RANKING_FIELDS = (
    "benchmark",
    "scale_factor",
    "phase",
    "stream_count",
    "power_sequence",
    "workload_revision",
    "money_arithmetic",
    "table_mode",
)


def _name_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


PLATFORM_NAMES = frozenset(
    _name_key(name)
    for name in (
        *PlatformRegistry.get_all_aliases(),
        *(
            spelling
            for key, row in PlatformRegistry.get_all_platform_metadata().items()
            for spelling in (key, row["display_name"])
        ),
    )
)
RUN_ID_RE = re.compile(r"[0-9a-f]{8}")
RUN_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:")
SCRIPT_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
SCANNED_SUFFIXES = SCRIPT_SUFFIXES | {".py"}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str
    text: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.kind}: {self.text}"


@dataclass(frozen=True)
class AllowlistEntry:
    path: str
    pattern: str
    reason: str

    def matches(self, finding: Finding) -> bool:
        return finding.path == self.path and self.pattern in finding.text


def is_allowed_path(path: str) -> bool:
    return path in ALLOWED_PATHS or path.startswith(ALLOWED_PREFIXES)


def _key_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _lookup_key(node: ast.AST) -> tuple[ast.AST, ast.AST] | None:
    if isinstance(node, ast.Subscript):
        return node.value, node.slice
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        return node.func.value, node.args[0]
    return None


def _unwrapped(node: ast.AST) -> ast.AST:
    while True:
        if isinstance(node, ast.Attribute) and node.attr == "value":
            node = node.value
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            node = node.values[0]
        elif not isinstance(node, ast.Call):
            return node
        elif isinstance(node.func, ast.Name) and (
            (node.func.id == "str" and len(node.args) == 1)
            or (node.func.id == "getattr" and len(node.args) >= 2 and _key_name(node.args[1]) == "value")
        ):
            node = node.args[0]
        elif isinstance(node.func, ast.Attribute) and node.func.attr in STRING_NORMALIZERS:
            node = node.func.value
        else:
            return node


def _is_stored_field(node: ast.AST, names: frozenset[str]) -> bool:
    node = _unwrapped(node)
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute):
        if node.attr in STORED_FIELDS:
            return True
        return node.attr == SUPPRESSED_FIELD and bool(TPC_METRICS_RE.search(ast.unparse(node.value)))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        return len(node.args) >= 2 and _key_name(node.args[1]) in STORED_FIELDS
    lookup = _lookup_key(node)
    if lookup is None:
        return False
    receiver, key = lookup
    name = _key_name(key)
    if name in STORED_FIELDS:
        return True
    return name == SUPPRESSED_FIELD and bool(TPC_METRICS_RE.search(ast.unparse(receiver)))


def _stored_names(tree: ast.AST) -> frozenset[str]:
    names = set(STORED_FIELDS)
    assignments = [
        (node.targets if isinstance(node, ast.Assign) else [node.target], node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None
    ]
    grew = True
    while grew:
        grew = False
        for targets, value in assignments:
            if not _is_stored_field(value, frozenset(names)):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in names:
                    names.add(target.id)
                    grew = True
    return frozenset(names)


def _has_context(nodes: Iterable[ast.AST]) -> bool:
    return any(CONTEXT_RE.search(ast.unparse(node)) for node in nodes)


def _is_class_value(node: ast.AST, *, in_context: bool) -> bool:
    value = _key_name(node)
    if value in DISTINCT_VALUES:
        return True
    if value in SHARED_VALUES:
        return in_context
    elements: list[ast.expr] | None = None
    if isinstance(node, ast.Set | ast.Tuple | ast.List):
        elements = list(node.elts)
    elif (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"set", "frozenset", "tuple"}
    ):
        if node.args and isinstance(node.args[0], ast.Set | ast.Tuple | ast.List):
            elements = list(node.args[0].elts)
    return elements is not None and any(_is_class_value(element, in_context=in_context) for element in elements)


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _compare_kind(node: ast.Compare, names: frozenset[str]) -> str | None:
    operands = [node.left, *node.comparators]
    if any(_is_none(operand) for operand in operands):
        return None
    if any(_is_stored_field(operand, names) for operand in operands):
        return "stored class field compared"
    for index, operand in enumerate(operands):
        others = operands[:index] + operands[index + 1 :]
        if _is_class_value(operand, in_context=_has_context(others)):
            return "rule class or lane value compared"
    return None


def _lookup_kind(node: ast.AST, names: frozenset[str]) -> str | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in STRING_TESTS
        and _is_stored_field(node.func.value, names)
    ):
        return "stored class field compared"
    lookup = _lookup_key(node)
    if lookup is None:
        return None
    receiver, key = lookup
    if _is_stored_field(key, names):
        return "lookup keyed by a stored class field"
    if _is_class_value(key, in_context=bool(CONTEXT_RE.search(ast.unparse(receiver)))):
        return "lookup keyed by a rule class or lane value"
    return None


def _condition_kind(node: ast.AST, names: frozenset[str]) -> str | None:
    if isinstance(node, ast.Match):
        return "stored class field matched" if _is_stored_field(node.subject, names) else None
    tests: list[ast.expr] = []
    if isinstance(node, ast.If | ast.IfExp | ast.While):
        tests = [node.test]
    elif isinstance(node, ast.BoolOp):
        tests = list(node.values)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        tests = [node.operand]
    elif isinstance(node, ast.comprehension):
        tests = list(node.ifs)
    if any(_is_stored_field(test, names) for test in tests):
        return "stored class field used as a condition"
    return None


def _dict_kind(node: ast.Dict) -> str | None:
    keys = [key for key in node.keys if key is not None]
    if any(_is_class_value(key, in_context=False) for key in keys):
        return "table keyed by rule class or lane values"
    return None


def scan_python(path: str, source: str) -> list[Finding]:
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        return [Finding(path, error.lineno or 0, "unparsable Python", str(error.msg))]
    names = _stored_names(tree)
    lines = source.splitlines()
    findings: list[Finding] = []
    for node in ast.walk(tree):
        kind: str | None = None
        if isinstance(node, ast.Compare):
            kind = _compare_kind(node, names)
        elif isinstance(node, ast.Subscript | ast.Call):
            kind = _lookup_kind(node, names)
        elif isinstance(node, ast.Dict):
            kind = _dict_kind(node)
        else:
            kind = _condition_kind(node, names)
        if kind is not None:
            line = getattr(node, "lineno", None) or node.target.lineno
            findings.append(Finding(path, line, kind, lines[line - 1].strip()))
    first_by_line: dict[int, Finding] = {}
    for finding in sorted(set(findings), key=lambda finding: (finding.line, finding.kind)):
        first_by_line.setdefault(finding.line, finding)
    return list(first_by_line.values())


_QUOTED = r"""['"`]{value}['"`]"""
_SCRIPT_FIELD_RE = re.compile(
    r"\b(?:" + "|".join(sorted(STORED_FIELDS)) + r")\b|tpc_?metrics\??\.\??suppressed\b|\[['\"]suppressed['\"]\]",
    re.IGNORECASE,
)
_SCRIPT_TEST_RE = re.compile(r"===?|!==?|\.includes\(|\.has\(|\bcase\b|\bin\b|\bif\s*\(|&&|\|\||\?\s|\[")
_SCRIPT_KEY_RE = re.compile(r"(?:^|[{,\s])[\"']?(?:" + "|".join(sorted(DISTINCT_VALUES)) + r")[\"']?\s*:")
_SCRIPT_DISTINCT_RE = re.compile("|".join(_QUOTED.format(value=re.escape(value)) for value in sorted(DISTINCT_VALUES)))
_SCRIPT_SHARED_RE = re.compile("|".join(_QUOTED.format(value=re.escape(value)) for value in sorted(SHARED_VALUES)))


def _script_kind(line: str) -> str | None:
    if _SCRIPT_KEY_RE.search(line):
        return "table keyed by rule class or lane values"
    if not _SCRIPT_TEST_RE.search(line):
        return None
    if _SCRIPT_FIELD_RE.search(line):
        return "stored class field compared"
    if _SCRIPT_DISTINCT_RE.search(line) or (_SCRIPT_SHARED_RE.search(line) and CONTEXT_RE.search(line)):
        return "rule class or lane value compared"
    return None


def scan_script(path: str, source: str) -> list[Finding]:
    findings: list[Finding] = []
    for number, raw in enumerate(source.splitlines(), start=1):
        line = raw.strip()
        if line.startswith(("//", "*", "/*")):
            continue
        kind = _script_kind(line)
        if kind is not None:
            findings.append(Finding(path, number, kind, line))
    return findings


def scan_source(path: str, source: str) -> list[Finding]:
    if path.endswith(".py"):
        return scan_python(path, source)
    return scan_script(path, source)


def _ranking_kinds(node: ast.AST) -> Iterator[tuple[int, str]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if _name_key(node.value) in PLATFORM_NAMES:
            yield node.lineno, "ranking code names a platform; record known_defects in the result's manifest instead"
        elif RUN_ID_RE.fullmatch(node.value) or RUN_TIMESTAMP_RE.match(node.value):
            yield node.lineno, "ranking code names a run; record known_defects in the result's manifest instead"
    elif isinstance(node, ast.ClassDef) and node.name == RANKING_KEY_CLASS:
        for field in node.body:
            if isinstance(field, ast.AnnAssign) and ast.unparse(field.target) not in RANKING_FIELDS:
                yield (
                    field.lineno,
                    "new field splits rankings; adr-results-policy.md rule 3 lists the only ones allowed",
                )


def scan_ranking_code(path: str, source: str) -> list[Finding]:
    lines = source.splitlines()
    found = {item for node in ast.walk(ast.parse(source, filename=path)) for item in _ranking_kinds(node)}
    return [Finding(path, line, kind, lines[line - 1].strip()) for line, kind in sorted(found)]


def tracked_files(root: Path) -> list[str]:
    output = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, encoding="utf-8", errors="replace"
    ).stdout
    return sorted(path for path in output.split("\0") if Path(path).suffix in SCANNED_SUFFIXES)


def scan_tree(root: Path, paths: Iterable[str]) -> Iterator[Finding]:
    for path in paths:
        scans = [scan_ranking_code] if path in RANKING_PATHS else []
        if not is_allowed_path(path):
            scans.append(scan_source)
        file_path = root / path
        if not scans or not file_path.is_file():
            continue
        source = file_path.read_text(encoding="utf-8", errors="replace")
        for scan in scans:
            yield from scan(path, source)


def load_allowlist(path: Path) -> tuple[list[AllowlistEntry], list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries: list[AllowlistEntry] = []
    problems: list[str] = []
    for index, item in enumerate(raw.get("entries", [])):
        reason = str(item.get("reason") or "").strip()
        entry = AllowlistEntry(str(item.get("path") or ""), str(item.get("pattern") or ""), reason)
        if not entry.path or not entry.pattern:
            problems.append(f"allowlist entry {index} needs a path and a pattern")
        if not reason:
            problems.append(f"allowlist entry {index} ({entry.path}) has no reason")
        entries.append(entry)
    if len(entries) > MAX_ALLOWLIST_ENTRIES:
        problems.append(
            f"allowlist has {len(entries)} entries, more than {MAX_ALLOWLIST_ENTRIES}: "
            "move the readers to the rule instead of widening the allowlist"
        )
    return entries, problems


def evaluate(findings: Iterable[Finding], entries: list[AllowlistEntry], *, report_stale: bool = True) -> list[str]:
    problems: list[str] = []
    site: dict[int, tuple[str, int]] = {}
    by_specificity = sorted(range(len(entries)), key=lambda index: -len(entries[index].pattern))
    for finding in findings:
        location = (finding.path, finding.line)
        matched = [index for index in by_specificity if entries[index].matches(finding)]
        free = [index for index in matched if site.get(index, location) == location]
        if free:
            site[free[0]] = location
        elif matched:
            problems.append(
                f"{finding.render()} (allowlist entry {matched[0]} already covers line {site[matched[0]][1]})"
            )
        else:
            problems.append(finding.render())
    if report_stale:
        problems.extend(
            f"stale allowlist entry {index}: {entry.path} no longer contains {entry.pattern!r}"
            for index, entry in enumerate(entries)
            if index not in site
        )
    return problems


def check(root: Path, allowlist: Path, paths: Iterable[str] | None = None) -> list[str]:
    entries, problems = load_allowlist(allowlist)
    files = tracked_files(root) if paths is None else list(paths)
    return problems + evaluate(scan_tree(root, files), entries, report_stale=paths is None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fail when code outside the corpus rule decides from stored class fields or rule class values, "
            "or when ranking code names a platform or run or gains a field that splits rankings."
        )
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--allowlist", type=Path, default=ALLOWLIST_PATH)
    parser.add_argument("paths", nargs="*", help="Repository-relative files to scan instead of every tracked file")
    args = parser.parse_args(argv)
    problems = check(args.root, args.allowlist, args.paths or None)
    if problems:
        print("Corpus rule reader guard failed:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print("Corpus rule reader guard passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
