from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET_CEILING = 192
SAME_METHOD_BASELINE = 211

_DATABASE_START = "# Files"
_DATABASE_END = "# Finished Make data base"
_RECIPE_MARKER = re.compile(r"^#  (?:recipe|commands) to execute \(from .*\):$")
_NO_RULE_FOR_COLON = re.compile(r"No rule to make target [`']:'")
_NOT_A_TARGET = "# Not a target:"
_LEADING_VARIABLE = re.compile(
    r"^[^#\s:][^:]*: (?P<name>[A-Za-z_][A-Za-z0-9_]*) (?::=|::=|\?=|\+=|=)(?: (?P<value>.*))?$"
)
_TRAILING_VARIABLE = re.compile(r"^# (?P<name>[A-Za-z_][A-Za-z0-9_]*) (?::=|=|\?=|\+=) ?(?P<value>.*)$")
_ROOTED_INCLUDE = re.compile(r"^include \$\(BENCHBOX_MAKEFILE_ROOT\)(?P<path>\S+)\s*$")

_FENCED_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_COMMAND_SUBSTITUTION = re.compile(r"\$\((?!MAKE\))(?P<body>[^()]*)\)")
_MAKE_KEYWORD = re.compile(r"(?:^|[ \t;&|(])(?:\$\(MAKE\)|make)[ \t]+", re.MULTILINE)
_CONTROL_WORDS = frozenset({"then", "do", "else", "if", "elif", "while", "until", "!"})
_COMMAND_WRAPPERS = frozenset({"env", "exec", "command", "time", "nohup", "nice", "sudo"})
_WRAPPED_COMMANDS = _COMMAND_WRAPPERS | {"make"}
_PUNCTUATION = frozenset("();&|<>")
_SEPARATORS = frozenset("();&|")
_COMMAND_END = frozenset("\n;&|)\\")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::=|[:+?]?=)")
_TARGET_NAME = re.compile(r"[a-z][a-z0-9.-]*[a-z0-9]")
_OPTIONS_WITH_VALUE = {"-C", "-f", "-I", "-o", "-W"}


@dataclass(frozen=True)
class MakeRule:
    header: str
    recipe: tuple[str, ...]
    variables: dict[str, str]

    @property
    def name(self) -> str:
        return self.header.split(":", 1)[0]

    @property
    def prerequisites(self) -> list[str]:
        return self.header.split(":", 1)[1].lstrip(":").split()


@lru_cache(maxsize=4)
def _database(root: Path) -> str:
    result = subprocess.run(
        ["make", "--no-print-directory", "-C", str(root), "-pRrq", ":"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    problems = [line for line in result.stderr.splitlines() if line.strip() and not _NO_RULE_FOR_COLON.search(line)]
    start = result.stdout.find(_DATABASE_START)
    end = result.stdout.find(_DATABASE_END)
    if problems or start < 0 or end < 0:
        raise RuntimeError(
            f"make could not read the rules in {root}: " + "; ".join(problems or [result.stderr.strip()])
        )
    return result.stdout[start:end]


def _paragraphs(root: Path) -> list[str]:
    return [paragraph.strip("\n") for paragraph in re.split(r"\n{2,}", _database(root)) if paragraph.strip()]


def _entry(lines: list[str]) -> MakeRule | None:
    variables: dict[str, str] = {}
    for position, line in enumerate(lines):
        if line == _NOT_A_TARGET:
            return None
        if line.startswith("#"):
            continue
        if assignment := _LEADING_VARIABLE.match(line):
            variables[assignment["name"]] = assignment["value"] or ""
            continue
        if ":" not in line:
            return None
        recipe: list[str] = []
        in_recipe = False
        for body in lines[position + 1 :]:
            if _RECIPE_MARKER.match(body):
                in_recipe = True
            elif in_recipe and body.startswith("\t") and body.strip():
                recipe.append(body)
            elif assignment := _TRAILING_VARIABLE.match(body):
                variables[assignment["name"]] = assignment["value"]
        return MakeRule(header=line, recipe=tuple(recipe), variables=variables)
    return None


def rules(root: Path) -> dict[str, MakeRule]:
    found: dict[str, MakeRule] = {}
    for paragraph in _paragraphs(root):
        rule = _entry(paragraph.splitlines())
        if rule is not None:
            found[rule.name] = rule
    return found


def targets(root: Path) -> list[str]:
    return sorted(name for name in rules(root) if name[:1].isalnum() and name != "$@")


def makefile_sources(root: Path) -> str:
    return _with_includes_expanded(root, root / "Makefile")


def _with_includes_expanded(root: Path, path: Path) -> str:
    parts: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        include = _ROOTED_INCLUDE.match(line)
        parts.append(_with_includes_expanded(root, root / include["path"]) if include else line)
    return "".join(parts)


class UnbalancedQuoteError(ValueError):
    def __init__(self, line: int) -> None:
        super().__init__(f"unbalanced quote in a make command on line {line}")
        self.line = line


def _scan(code: str, start: int, stop: int, *, until_command_end: bool) -> tuple[str, int]:
    quote = ""
    index = start
    while index < stop:
        char = code[index]
        if char == "\\" and quote != "'" and not (until_command_end and not quote):
            index += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or code[index - 1] in " \t\n;&|("):
            newline = code.find("\n", index, stop)
            if newline < 0:
                return ("" if until_command_end else "#"), stop
            index = newline
            continue
        elif until_command_end and char in _COMMAND_END:
            return quote, index
        index += 1
    return quote, min(index, stop)


def _quote_state(code: str, stop: int) -> str:
    return _scan(code, 0, stop, until_command_end=False)[0]


def _command_end(code: str, start: int) -> int | None:
    quote, end = _scan(code, start, len(code), until_command_end=True)
    return None if quote else end


def _command_targets(words: list[str]) -> set[str]:
    named: set[str] = set()
    tokens = iter(words)
    for token in tokens:
        if token in _OPTIONS_WITH_VALUE:
            next(tokens, None)
        elif assignment := _ASSIGNMENT.match(token):
            for invocation in _make_invocations(token[assignment.end() :]):
                named |= _command_targets(invocation)
        elif token.startswith("-"):
            continue
        elif _TARGET_NAME.fullmatch(token):
            named.add(token)
        else:
            break
    return named


def _code_targets(code: str, first_line: int) -> set[str]:
    named: set[str] = set()
    position = 0
    while keyword := _MAKE_KEYWORD.search(code, position):
        state = _quote_state(code, keyword.start())
        if state == "#":
            end = next((i for i in range(keyword.end(), len(code)) if code[i] in _COMMAND_END), len(code))
            named |= _command_targets(code[keyword.end() : end].split())
            position = end
            continue
        if state:
            position = keyword.start() + 1
            continue
        line = first_line + code.count("\n", 0, keyword.end())
        end = _command_end(code, keyword.end())
        if end is None:
            raise UnbalancedQuoteError(line)
        named |= _command_targets(shlex.split(code[keyword.end() : end], comments=True))
        position = end
    return named


def _is_punctuation(token: str) -> bool:
    return bool(token) and set(token) <= _PUNCTUATION


def _wrapper_argument(tokens: list[str], index: int) -> bool:
    token = tokens[index]
    if token.startswith("-") or _ASSIGNMENT.match(token):
        return True
    return tokens[index - 1].startswith("-") and index + 1 < len(tokens) and tokens[index + 1] in _WRAPPED_COMMANDS


def _make_invocations(text: str) -> list[list[str]]:
    lexer = shlex.shlex(text.replace("$(MAKE)", "make"), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    invocations: list[list[str]] = []
    command_start = True
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if _is_punctuation(token):
            command_start = bool(_SEPARATORS & set(token))
        elif command_start and (token in _CONTROL_WORDS or _ASSIGNMENT.match(token)):
            continue
        elif command_start and token in _COMMAND_WRAPPERS:
            while index < len(tokens) and _wrapper_argument(tokens, index):
                index += 1
        elif command_start:
            command_start = False
            if token == "make":
                end = next((i for i in range(index, len(tokens)) if _is_punctuation(tokens[i])), len(tokens))
                invocations.append(tokens[index:end])
                index = end
    return invocations


def _without_foreign_substitution(substitution: re.Match[str]) -> str:
    return substitution[0] if _make_invocations(substitution["body"]) else ""


def named_targets(markdown: str) -> set[str]:
    named: set[str] = set()
    for block in (*_FENCED_BLOCK.finditer(markdown), *_INLINE_CODE.finditer(markdown)):
        code = _COMMAND_SUBSTITUTION.sub(_without_foreign_substitution, block[1])
        named |= _code_targets(code, markdown.count("\n", 0, block.start(1)) + 1)
    return named


def documentation(root: Path) -> list[Path]:
    paths = [root / "AGENTS.md", root / "CONTRIBUTING.md"]
    decision_records = root / "docs" / "internal" / "adr"
    paths += sorted(path for path in (root / "docs").rglob("*.md") if not path.is_relative_to(decision_records))
    paths += sorted((root / ".claude" / "skills").rglob("*.md"))
    return [path for path in paths if path.is_file()]


def missing_documented_targets(root: Path) -> dict[str, list[str]]:
    defined = set(targets(root))
    missing: dict[str, list[str]] = defaultdict(list)
    for path in documentation(root):
        for target in sorted(named_targets(path.read_text(encoding="utf-8")) - defined):
            missing[target].append(path.relative_to(root).as_posix())
    return dict(missing)


def unbalanced_quotes(root: Path) -> list[str]:
    problems: list[str] = []
    for path in documentation(root):
        try:
            named_targets(path.read_text(encoding="utf-8"))
        except UnbalancedQuoteError as error:
            problems.append(f"{path.relative_to(root).as_posix()}:{error.line}: {error}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail if documentation names a make target that does not exist.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    arguments = parser.parse_args(argv)
    root = arguments.root.resolve()
    problems = unbalanced_quotes(root)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    missing = missing_documented_targets(root)
    for target, paths in sorted(missing.items()):
        print(f"make {target}: no such target, named in {', '.join(paths)}", file=sys.stderr)
    if missing:
        return 1
    print("Every make target named in the documentation exists.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
