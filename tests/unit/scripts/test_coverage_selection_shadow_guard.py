from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from scripts import coverage_test_selection as sel

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ROOT_NAME = re.compile(r"^(_?(REPO|PROJECT|REPOSITORY)(_ROOT|_DIR)?|_?ROOT(_DIR)?|[A-Z_]*(REPO|PROJECT)_ROOT)$")
_PREFILTER = ("subprocess", "__file__", "ROOT", "REPO")


def _reads_repository_or_runs_subprocess(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "subprocess" for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "subprocess":
            return True
        if isinstance(node, ast.Name) and (node.id == "__file__" or _ROOT_NAME.match(node.id)):
            return True
        if isinstance(node, ast.Attribute) and _ROOT_NAME.match(node.attr):
            return True
        if isinstance(node, ast.alias) and _ROOT_NAME.match(node.asname or node.name):
            return True
    return False


def _is_medium_module(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
        ):
            return "medium" in {child.attr for child in ast.walk(node.value) if isinstance(child, ast.Attribute)}
    return False


def _repo_reading_medium_modules() -> set[str]:
    found: set[str] = set()
    for path in (_REPO_ROOT / "tests").rglob("test_*.py"):
        text = path.read_text(encoding="utf-8")
        if "medium" not in text or not any(token in text for token in _PREFILTER):
            continue
        tree = ast.parse(text)
        if _is_medium_module(tree) and _reads_repository_or_runs_subprocess(tree):
            found.add(path.relative_to(_REPO_ROOT).as_posix())
    return found


def _uncovered(always_select: set[str]) -> list[str]:
    return sorted(_repo_reading_medium_modules() - always_select)


def _guard() -> None:
    if sel.SELECTION_SHADOW:
        pytest.skip("selection is in shadow mode and escalates to the full tier")
    assert _uncovered(set(sel.load_always_select(_REPO_ROOT))) == []


def test_always_select_list_covers_repository_reading_medium_modules_when_selection_leaves_shadow() -> None:
    _guard()


def test_leaving_shadow_without_the_always_select_list_fails_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sel, "SELECTION_SHADOW", False)
    monkeypatch.setattr(sel, "ALWAYS_SELECT_PATH", "tests/fixtures/absent_always_select.txt")
    with pytest.raises(AssertionError):
        _guard()


def test_leaving_shadow_with_the_always_select_list_passes_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sel, "SELECTION_SHADOW", False)
    _guard()


def test_always_select_entries_are_sorted_existing_test_files() -> None:
    entries = (_REPO_ROOT / sel.ALWAYS_SELECT_PATH).read_text(encoding="utf-8").split()
    assert entries == sorted(set(entries))
    assert [entry for entry in entries if not (_REPO_ROOT / entry).is_file()] == []


@pytest.mark.parametrize(
    "source",
    [
        "from tests.paths import REPO_ROOT\n",
        "ROOT = Path('.')\n",
        "import tests.paths as paths\nx = paths.REPO_ROOT\n",
        "PROJECT_ROOT = Path('.')\n",
        "import subprocess\n",
        "x = __file__\n",
    ],
)
def test_detector_flags_shared_root_constants_subprocess_and_file_readers(source: str) -> None:
    assert _reads_repository_or_runs_subprocess(ast.parse(source)) is True


def test_detector_ignores_modules_that_use_none_of_them() -> None:
    assert _reads_repository_or_runs_subprocess(ast.parse("import json\nx = 1\n")) is False
