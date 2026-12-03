from __future__ import annotations

import ast
import json
import re
import textwrap
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

import pytest

from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.core.removed_options import (
    DEPLOYMENT_OPTION_KEYS,
    manifest_key,
    removed_option_pairs,
)
from benchbox.core.schemas import DatabaseConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[2]
EXCLUSIONS_FILE = ROOT / "quality" / "removed-option-guard-exclusions.json"
SCAN_ROOTS = ("tests", "examples", "docs", ".github/workflows")
SCAN_SUFFIXES = {".py", ".ipynb", ".md", ".yml", ".yaml"}
SKIPPED_PARTS = {"results-data", "__pycache__", "node_modules"}
POLARS_STREAMING_FLAG = "--polars-streaming"
GET_ADAPTER_NAMED_PARAMS = {"mode", "deployment"}
PLATFORM_CONFIG_KEYWORD = "platform_config"
PLATFORM_OPTIONS_KEYWORD = "platform_options"
DATABASE_CONFIG_FIELDS = set(DatabaseConfig.model_fields)

PLATFORM_OPTION_FLAG = re.compile(r"--platform-option(?:=|[\s\"',]+)[\"']?([A-Za-z_][\w.-]*)=")
PLATFORM_OPTION_TAIL = re.compile(r"--platform-option[\s\"',]*$")
LIST_MARKER = re.compile(r"^\s*-\s+")
PLATFORM_FLAG = re.compile(r"--platform(?:=|[\s\"',]+)[\"']?([A-Za-z][\w:-]*)")
FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*(\w*)")
PYTHON_FENCE_LANGUAGES = {"python", "py", "python3", "ipython", "pycon"}
PROMPT = re.compile(r"^[ \t]*(?:>>>|\.\.\.)(?: |$)")


@lru_cache(maxsize=1)
def _removed_keys_by_platform() -> dict[str, frozenset[str]]:
    grouped: dict[str, set[str]] = {}
    for platform, key in removed_option_pairs():
        grouped.setdefault(platform, set()).add(key)
    for platform, keys in DEPLOYMENT_OPTION_KEYS.items():
        grouped.setdefault(platform, set()).update(keys)
    return {platform: frozenset(keys) for platform, keys in grouped.items()}


@lru_cache(maxsize=1)
def _all_removed_keys() -> frozenset[str]:
    return frozenset().union(*_removed_keys_by_platform().values())


@lru_cache(maxsize=1)
def _adapter_class_platforms() -> dict[str, str]:
    return {entry.adapter.class_name: entry.key for entry in PLATFORM_MANIFEST if entry.adapter is not None}


@lru_cache(maxsize=1)
def _python_prefilter() -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    alternation = "|".join(sorted(map(re.escape, _all_removed_keys())))
    context = re.compile(
        r"get_adapter|create_adapter|from_config|Adapter\(|DatabaseConfig|platform_config|platform_options"
    )
    dict_key = re.compile(rf"""["'](?:{alternation})["']\s*[:\]]""")
    kwarg = re.compile(
        rf"(?:get_adapter|create_adapter|from_config|Adapter|DatabaseConfig)\([^#]{{0,300}}?\b(?:{alternation})\s*=(?!=)"
    )
    return context, dict_key, kwarg


def _may_use_removed_keys(source: str) -> bool:
    context, dict_key, kwarg = _python_prefilter()
    return bool(context.search(source) and (dict_key.search(source) or kwarg.search(source)))


def _removed_keys(platform: str | None) -> frozenset[str]:
    if platform is None:
        return _all_removed_keys()
    return _removed_keys_by_platform().get(manifest_key(platform), frozenset())


def _text_hits(text: str, label: str) -> list[str]:
    if POLARS_STREAMING_FLAG not in text and "--platform-option" not in text:
        return []
    hits: list[str] = []
    lines = text.splitlines()
    for number, line in enumerate(lines, start=1):
        if POLARS_STREAMING_FLAG in line:
            hits.append(f"{label}:{number}: {POLARS_STREAMING_FLAG}")
        if "--platform-option" not in line or " not in " in line:
            continue
        logical = line
        end = number
        while logical.rstrip().endswith("\\") and end < len(lines):
            logical = logical.rstrip()[:-1] + " " + lines[end]
            end += 1
        while PLATFORM_OPTION_TAIL.search(logical.rstrip()) and end < len(lines):
            continuation = LIST_MARKER.sub("", lines[end])
            logical = f"{logical.rstrip()} {continuation.strip()}"
            end += 1
        window = logical if PLATFORM_FLAG.search(logical) else "\n".join(lines[max(0, number - 3) : number + 2])
        platforms = {match.group(1) for match in PLATFORM_FLAG.finditer(window)}
        candidates = [manifest_key(platform) for platform in platforms] or [None]
        for match in PLATFORM_OPTION_FLAG.finditer(logical):
            key = match.group(1)
            if any(key in _removed_keys(platform) for platform in candidates):
                hits.append(f"{label}:{number}: --platform-option {key}=")
    return hits


def _dict_keys(node: ast.expr | None, named: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Dict):
        return {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
    if isinstance(node, ast.Name):
        return named.get(node.id, set())
    return set()


def _const_str(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _call_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _call_keys(call: ast.Call, named: dict[str, set[str]]) -> tuple[str | None, set[str], bool] | None:
    name = _call_name(call)
    splatted: set[str] = set()
    for kw in call.keywords:
        if kw.arg is None:
            splatted |= _dict_keys(kw.value, named)
    explicit = {kw.arg for kw in call.keywords if kw.arg}
    if name == "get_adapter":
        platform = _const_str(call.args[0]) if call.args else _const_str(_keyword(call, "platform"))
        return platform, splatted | (explicit - GET_ADAPTER_NAMED_PARAMS - {"platform"}), True
    if name == "create_adapter":
        platform = _const_str(call.args[0]) if call.args else _const_str(_keyword(call, "platform_name"))
        config = call.args[1] if len(call.args) > 1 else _keyword(call, "config")
        keys = splatted | _dict_keys(config, named) | (explicit - {"platform_name", "config"})
        return platform, keys, True
    if name == "from_config":
        receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
        receiver_name = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", "")
        platform = _adapter_class_platforms().get(receiver_name)
        if platform is None:
            return None
        config = call.args[0] if call.args else _keyword(call, "config")
        return platform, splatted | _dict_keys(config, named), True
    if name in _adapter_class_platforms():
        return _adapter_class_platforms()[name], splatted | explicit, True
    if name == "DatabaseConfig":
        keys = splatted | _dict_keys(_keyword(call, "options"), named)
        keys |= explicit - DATABASE_CONFIG_FIELDS
        return _const_str(_keyword(call, "type")), keys, True
    platform = _const_str(_keyword(call, "platform"))
    keys = _dict_keys(_keyword(call, PLATFORM_CONFIG_KEYWORD), named)
    if platform is not None:
        keys |= _dict_keys(_keyword(call, PLATFORM_OPTIONS_KEYWORD), named)
    if not keys:
        return None
    return platform, keys, True


def _calls_under_raises(tree: ast.Module) -> set[int]:
    covered: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.With) and any(
            isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) == "raises" for item in node.items
        ):
            covered.update(id(child) for statement in node.body for child in ast.walk(statement))
    return covered


FACTORY_NAMES = {"get_adapter", "create_adapter", "from_config", "DatabaseConfig"}
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _scope_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, FUNCTION_NODES):
            pending.extend(ast.iter_child_nodes(node))


def _scoped_calls(scope: ast.AST, inherited: dict[str, set[str]] | None = None) -> Iterator[tuple[ast.Call, dict]]:
    nodes = sorted(_scope_nodes(scope), key=lambda node: (getattr(node, "lineno", 0), getattr(node, "col_offset", 0)))
    named: dict[str, set[str]] = {name: set(keys) for name, keys in (inherited or {}).items()}
    for node in nodes:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    named.setdefault(target.id, set()).update(_dict_keys(node.value, named))
    for node in nodes:
        if isinstance(node, ast.Call):
            yield node, named
        if isinstance(node, FUNCTION_NODES):
            yield from _scoped_calls(node, named)


def _unparsable_python_hits(source: str, label: str, line_offset: int) -> list[str]:
    _, dict_key, kwarg = _python_prefilter()
    hits: list[str] = []
    for pattern in (dict_key, kwarg):
        for match in pattern.finditer(source):
            number = source.count("\n", 0, match.end()) + 1 + line_offset
            hits.append(f"{label}:{number}: unparsable python uses a removed option")
    return hits


def _may_carry_options(call: ast.Call) -> bool:
    name = _call_name(call)
    if name in FACTORY_NAMES or name in _adapter_class_platforms():
        return True
    return any(kw.arg in (PLATFORM_CONFIG_KEYWORD, "platform") for kw in call.keywords)


def _python_hits(source: str, label: str, line_offset: int = 0) -> list[str]:
    if not _may_use_removed_keys(source):
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _unparsable_python_hits(source, label, line_offset)
    candidates: list[tuple[ast.Call, list[str]]] = []
    for call, named in _scoped_calls(tree):
        if not _may_carry_options(call):
            continue
        found = _call_keys(call, named)
        if found is None:
            continue
        platform, keys, _ = found
        removed = sorted(keys & _removed_keys(platform))
        if removed:
            candidates.append((call, removed))
    if not candidates:
        return []
    asserted_rejections = _calls_under_raises(tree)
    return [
        f"{label}:{call.lineno + line_offset}: {_call_name(call)}({key}=...)"
        for call, removed in candidates
        if id(call) not in asserted_rejections
        for key in removed
    ]


def _notebook_hits(text: str, label: str) -> list[str]:
    cells = json.loads(text).get("cells", [])
    sources = ["".join(cell.get("source", [])) for cell in cells]
    hits: list[str] = []
    for index, source in enumerate(sources):
        hits.extend(_text_hits(source, f"{label}[cell {index}]"))
    code = "\n".join(
        "\n".join(line for line in source.splitlines() if not line.lstrip().startswith(("%", "!")))
        for source, cell in zip(sources, cells, strict=True)
        if cell.get("cell_type") == "code"
    )
    hits.extend(_python_hits(code, label))
    return hits


def _fenced_blocks(text: str) -> Iterator[tuple[str, str, int]]:
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        opening = FENCE_OPEN.match(lines[index])
        if opening is None:
            index += 1
            continue
        fence, language = opening.group(1), opening.group(2).lower()
        closing = re.compile(rf"^[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
        start = index + 1
        end = start
        while end < len(lines) and not closing.match(lines[end]):
            end += 1
        yield language, "\n".join(lines[start:end]), index + 1
        index = end + 1


def _pycon_source(body: str) -> str:
    return "\n".join(PROMPT.sub("", line, count=1) if PROMPT.match(line) else "" for line in body.splitlines())


def _markdown_hits(text: str, label: str) -> list[str]:
    hits: list[str] = []
    for language, body, offset in _fenced_blocks(text):
        body = textwrap.dedent(body)
        hits.extend(_text_hits(body, label))
        if language in PYTHON_FENCE_LANGUAGES:
            source = _pycon_source(body) if language == "pycon" else body
            hits.extend(_python_hits(source, label, offset))
    return hits


def scan_text(path: Path, text: str, label: str) -> list[str]:
    if path.suffix == ".py":
        return _text_hits(text, label) + _python_hits(text, label)
    if path.suffix == ".ipynb":
        return _notebook_hits(text, label)
    if path.suffix == ".md":
        return _markdown_hits(text, label)
    return _text_hits(text, label)


def _exclusions() -> dict[str, frozenset[str] | None]:
    data = json.loads(EXCLUSIONS_FILE.read_text(encoding="utf-8"))
    return {
        entry["path"]: frozenset(entry["allowed_hits"]) if "allowed_hits" in entry else None for entry in data["files"]
    }


def _hit_description(hit: str) -> str:
    return hit.split(": ", 1)[1]


def _scan_files() -> Iterator[Path]:
    for root in SCAN_ROOTS:
        base = ROOT / root
        for path in sorted(base.rglob("*")):
            if path.suffix in SCAN_SUFFIXES and path.is_file() and not SKIPPED_PARTS & set(path.parts):
                yield path


@lru_cache(maxsize=1)
def _raw_repository_hits() -> dict[str, list[str]]:
    needles = re.compile("|".join(sorted(map(re.escape, (*_all_removed_keys(), POLARS_STREAMING_FLAG)))).encode())
    entrypoints = re.compile(
        rb"--platform-option|--polars-streaming|get_adapter|create_adapter|from_config|Adapter\(|DatabaseConfig"
        rb"|platform_config|platform_options"
    )
    prefix = len(ROOT.as_posix()) + 1
    result: dict[str, list[str]] = {}
    for path in _scan_files():
        data = path.read_bytes()
        if not needles.search(data) or not entrypoints.search(data):
            continue
        text = data.decode("utf-8", errors="replace")
        rel = path.as_posix()[prefix:]
        hits = scan_text(path, text, rel)
        if hits:
            result[rel] = hits
    return result


def _repository_hits() -> dict[str, list[str]]:
    excluded = _exclusions()
    result: dict[str, list[str]] = {}
    for rel, hits in _raw_repository_hits().items():
        if rel in excluded:
            allowed = excluded[rel]
            if allowed is None:
                continue
            hits = [hit for hit in hits if _hit_description(hit) not in allowed]
        if hits:
            result[rel] = hits
    return result


class TestRepositoryGuard:
    def test_no_removed_platform_options_in_tests_examples_docs_or_workflows(self):
        offenders = [hit for hits in _repository_hits().values() for hit in hits]

        assert not offenders, "removed platform options still used:\n" + "\n".join(offenders)

    def test_exclusions_exist_and_are_scoped_to_removal_tests(self):
        entries = json.loads(EXCLUSIONS_FILE.read_text(encoding="utf-8"))["files"]

        stale = [entry["path"] for entry in entries if not (ROOT / entry["path"]).is_file()]
        assert not stale, f"stale exclusions: {stale}"
        raw = _raw_repository_hits()
        unused = [
            entry["path"]
            for entry in entries
            if not raw.get(entry["path"])
            or not {_hit_description(hit) for hit in raw[entry["path"]]} >= set(entry.get("allowed_hits", ()))
        ]
        assert not unused, f"exclusions that no longer match a hit: {unused}"
        assert len({entry["path"] for entry in entries}) == len(entries)
        assert all(entry.get("reason") for entry in entries)


class TestDetection:
    @pytest.mark.parametrize(
        "text",
        [
            "benchbox run --platform snowflake --platform-option warehouse=X",
            "benchbox run --platform snowflake:x --platform-option warehouse_size=L",
            "benchbox run --platform clickhouse \\\n  --platform-option mode=local",
            "benchbox run --platform-option deployment_mode=local",
            "benchbox run --polars-streaming",
            '["--platform", "databend", "--platform-option", "deployment_mode=cloud"]',
            "benchbox run --platform snowflake --platform-option\n  warehouse=X",
            "args:\n  - --platform\n  - snowflake\n  - --platform-option\n  - warehouse=X",
        ],
    )
    def test_text_positives(self, text):
        assert _text_hits(text, "x")

    @pytest.mark.parametrize(
        "text",
        [
            "benchbox run --platform snowflake --platform-option compute_resource=X",
            "benchbox run --platform duckdb --platform-option warehouse=X",
            "benchbox run --platform snowflake --platform-option database=X",
        ],
    )
    def test_text_negatives(self, text):
        assert not _text_hits(text, "x")

    @pytest.mark.parametrize(
        "source",
        [
            'get_adapter("snowflake", warehouse="W")',
            'get_adapter("snowflake", **{"warehouse_size": "L"})',
            'SnowflakeAdapter(warehouse="W")',
            'cfg = {"warehouse": "W"}\nget_adapter("snowflake", **cfg)',
            'DatabaseConfig(type="snowflake", name="n", options={"warehouse": "W"})',
            'cfg = {"warehouse_size": "S"}\nrun(platform_config=cfg)',
            'get_adapter("clickhouse", deployment_mode="local")',
            'run(platform="snowflake", platform_options={"warehouse": "W"})',
            'get_adapter("snowflake", warehouse="W")\n%magic here (',
        ],
    )
    def test_python_positives(self, source):
        assert _python_hits(source, "x")

    @pytest.mark.parametrize(
        "source",
        [
            'snowflake.connector.connect(account="a", warehouse="W")',
            'get_adapter("duckdb", mode="dataframe")',
            'get_adapter("snowflake", compute_resource="W", compute_size="L")',
            'insert_rows(table, rows, mode="append")',
            'Client(server, mode="stdio")',
            'get_adapter("duckdb", warehouse="W")',
            'DatabaseConfig(type="snowflake", name="n", options={"compute_resource": "W"})',
        ],
    )
    def test_python_negatives(self, source):
        assert not _python_hits(source, "x")

    def test_notebook_cell_sources_are_scanned(self):
        notebook = {
            "cells": [
                {"cell_type": "code", "source": ["cfg = {\n", '    "warehouse": "W",\n', "}\n"]},
                {"cell_type": "code", "source": ['get_adapter("snowflake", **cfg)\n']},
            ]
        }

        assert _notebook_hits(json.dumps(notebook), "nb")

    def test_notebook_with_unparsable_cell_is_still_scanned(self):
        notebook = {
            "cells": [
                {"cell_type": "code", "source": ["%%bash\n", "ls ?\n", 'get_adapter("snowflake", warehouse="W")\n']},
            ]
        }

        assert _notebook_hits(json.dumps(notebook), "nb")

    def test_unparsable_markdown_python_block_is_still_scanned(self):
        doc = '```python\nget_adapter("snowflake", warehouse="W")\n$ oops (\n```\n'

        assert _markdown_hits(doc, "doc.md")

    @pytest.mark.parametrize(
        "doc",
        [
            "```python3\nget_adapter('snowflake', warehouse='W')\n```\n",
            "~~~python\nget_adapter('snowflake', warehouse='W')\n~~~\n",
            "- item\n\n  ```py\n  get_adapter('snowflake', warehouse='W')\n  ```\n",
            "```ipython\nget_adapter('snowflake', warehouse='W')\n```\n",
            "```pycon\n>>> get_adapter('snowflake', warehouse='W')\n<Adapter>\n```\n",
            "````bash\n```\nbenchbox run --platform snowflake --platform-option warehouse=W\n```\n````\n",
            "~~~bash\nbenchbox run --platform snowflake --platform-option warehouse=W\n~~~\n",
        ],
    )
    def test_markdown_fence_variants_are_scanned(self, doc):
        assert _markdown_hits(doc, "doc.md")

    def test_markdown_fence_variants_without_removed_keys_are_clean(self):
        assert not _markdown_hits("~~~python\nget_adapter('snowflake', compute_resource='W')\n~~~\n", "doc.md")
        assert not _markdown_hits("```pycon\n>>> x = 1\nget_adapter('snowflake', warehouse='W')\n```\n", "doc.md")

    @pytest.mark.parametrize(
        "source",
        [
            'PlatformRegistry.create_adapter("snowflake", {"warehouse": "W"})',
            'PlatformRegistry.create_adapter("snowflake", config={"warehouse": "W"})',
            'PlatformRegistry.create_adapter("snowflake", **{"warehouse": "W"})',
            'cfg = {"warehouse": "W"}\nPlatformRegistry.create_adapter("snowflake", cfg)',
            'SnowflakeAdapter.from_config({"warehouse": "W"})',
            'get_adapter(name, warehouse="W")',
        ],
    )
    def test_adapter_factory_positives(self, source):
        assert _python_hits(source, "x")

    @pytest.mark.parametrize(
        "source",
        [
            'PlatformRegistry.create_adapter("snowflake", {"compute_resource": "W"})',
            'PlatformRegistry.create_adapter("duckdb", {"warehouse": "W"})',
            'SnowflakeAdapter.from_config({"compute_resource": "W"})',
            'DuckDBAdapter.from_config({"warehouse": "W"})',
            'get_adapter(name, compute_resource="W")',
            'Other.from_config({"warehouse": "W"})',
        ],
    )
    def test_adapter_factory_negatives(self, source):
        assert not _python_hits(source, "x")

    def test_dict_names_do_not_leak_between_functions(self):
        source = (
            "def a():\n    config = {'warehouse': 'W'}\n    return config\n\n"
            "def b():\n    config = {'x': 1}\n    return SnowflakeAdapter.from_config(config)\n"
        )

        assert not _python_hits(source, "x")

    def test_markdown_code_blocks_are_scanned(self):
        doc = "text\n```bash\nbenchbox run --platform snowflake --platform-option warehouse=W\n```\n"

        assert _markdown_hits(doc, "doc.md")
        assert not _markdown_hits("prose --platform-option warehouse=W\n", "doc.md")
