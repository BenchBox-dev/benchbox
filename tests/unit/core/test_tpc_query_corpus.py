from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

REPO_ROOT = Path(__file__).resolve().parents[3]
CORPUS_DIR = REPO_ROOT / "tests" / "fixtures" / "tpc_query_corpus"
BINARIES_DIR = REPO_ROOT / "benchbox" / "_binaries"
TEMPLATES_DIR = BINARIES_DIR / "tpc-ds" / "templates" / "query_templates"


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    return json.loads((CORPUS_DIR / "manifest.json").read_text(encoding="utf-8"))


def python_sources() -> Iterator[Path]:
    for path in (REPO_ROOT / "benchbox").rglob("*.py"):
        if "_vendor" not in path.parts:
            yield path


def calls_to(tree: ast.AST, callee: str) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(callee)]


def test_dialect_coverage_is_netezza_only(manifest: dict[str, Any]) -> None:
    dialects = manifest["tpcds"]["dialects"]
    assert dialects["captured"] == ["netezza"]
    assert dialects["passed_by_benchbox"] == ["netezza"]
    assert dialects["accepted_by_dsqgen_templates"] == sorted(
        path.stem for path in TEMPLATES_DIR.glob("*.tpl") if not path.stem.startswith("query")
    )
    assert "netezza" in dialects["accepted_by_dsqgen_templates"]


def test_every_dsqgen_dialect_site_is_listed_and_defaults_to_netezza(manifest: dict[str, Any]) -> None:
    sites = manifest["tpcds"]["dialects"]["call_sites"]
    pattern = re.compile(r"\{_?opt\}DIALECT|tpcds_option\([\"']dialect")
    command_sites = {
        path.relative_to(REPO_ROOT).as_posix() for path in python_sources() if pattern.search(path.read_text("utf-8"))
    }
    assert command_sites == {
        "benchbox/core/tpcds/c_tools.py",
        "benchbox/core/tpcds/streams.py",
    }
    for site in sites:
        source = (REPO_ROOT / site["file"]).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for anchor in site["anchors"]:
            assert anchor in source, (site["file"], anchor)
        for call in site["calls"]:
            found = calls_to(tree, call["callee"])
            assert found, (site["file"], call["callee"])
            for node in found:
                keywords = {keyword.arg: ast.unparse(keyword.value) for keyword in node.keywords}
                assert ("dialect" in keywords) == call["dialect_keyword"], (site["file"], call["callee"])
                if call["dialect_keyword"]:
                    assert keywords["dialect"] == call["dialect_value"]
    assert {site["file"] for site in sites} >= command_sites


def test_base_dialect_is_always_netezza() -> None:
    defined = []
    for path in python_sources():
        source = path.read_text(encoding="utf-8")
        if "def get_tpc_base_dialect" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef) and node.name == "get_tpc_base_dialect":
                defined.append(path.relative_to(REPO_ROOT).as_posix())
                returns = [child.value for child in ast.walk(node) if isinstance(child, ast.Return)]
                assert returns
                assert all(isinstance(value, ast.Constant) and value.value == "netezza" for value in returns)
    assert defined == ["benchbox/platforms/base/dialect_translation.py"]


DSQGEN_CALLEES = (
    "dsqgen.generate",
    "generate_with_parameters",
    "generate_parameter_log",
    "generate_dsqgen_streams",
)
TPCDS_MANAGER_CALLEES = ("query_manager.get_query", "query_manager.get_all_queries")


def test_no_call_in_the_repository_passes_a_literal_dialect_to_dsqgen(manifest: dict[str, Any]) -> None:
    expected = manifest["tpcds"]["dialects"]["argument_expressions"]
    base_dialect: set[str] = set()
    dsqgen_dialect: set[str] = set()
    for path in python_sources():
        source = path.read_text(encoding="utf-8")
        if "dialect" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call):
                if ast.unparse(node.func).endswith("generate_dsqgen_streams") and len(node.args) > 3:
                    dsqgen_dialect.add(ast.unparse(node.args[3]))
                for keyword in node.keywords:
                    if keyword.arg == "base_dialect":
                        base_dialect.add(ast.unparse(keyword.value))
                    elif keyword.arg == "dialect":
                        callee = ast.unparse(node.func)
                        tpcds_manager = "tpcds" in path.relative_to(REPO_ROOT).as_posix() and callee.endswith(
                            TPCDS_MANAGER_CALLEES
                        )
                        if callee.endswith(DSQGEN_CALLEES) or tpcds_manager:
                            dsqgen_dialect.add(ast.unparse(keyword.value))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "base_dialect":
                        base_dialect.add(ast.unparse(value))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "base_dialect"
                    ):
                        base_dialect.add(ast.unparse(node.value))
    assert sorted(base_dialect) == expected["base_dialect"]
    assert sorted(dsqgen_dialect) == expected["dsqgen_dialect"]
