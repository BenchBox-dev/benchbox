from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.utilities.fast_tier_collection import FAST_TIER_EXPRESSION, cannot_hold_fast_tests

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _skipped(path: Path, text: str, expression: str = FAST_TIER_EXPRESSION, args: tuple[str, ...] = (".",)) -> bool:
    path.write_text(text, encoding="utf-8")
    config = SimpleNamespace(
        option=SimpleNamespace(markexpr=expression),
        args=list(args),
        invocation_params=SimpleNamespace(dir=path.parent),
        stash=pytest.Stash(),
    )
    return cannot_hold_fast_tests(path, config)


@pytest.mark.parametrize("name", ["test_other.py", "other_test.py"])
def test_fast_tier_skips_a_test_file_that_never_mentions_fast(tmp_path: Path, name: str) -> None:
    assert _skipped(tmp_path / name, "def test_a(): pass\n")


@pytest.mark.parametrize("text", ["pytestmark = pytest.mark.fast\n", "pytestmark = FAST_MARKS\n"])
def test_fast_tier_keeps_a_file_that_mentions_fast(tmp_path: Path, text: str) -> None:
    assert not _skipped(tmp_path / "test_quick.py", text)


@pytest.mark.parametrize("name", ["conftest.py", "__init__.py", "test_data.json"])
def test_files_that_are_not_test_modules_are_never_skipped(tmp_path: Path, name: str) -> None:
    assert not _skipped(tmp_path / name, "")


@pytest.mark.parametrize("expression", ["", "fast", "not slow", "medium and not (slow or stress)"])
def test_other_expressions_collect_every_file(tmp_path: Path, expression: str) -> None:
    assert not _skipped(tmp_path / "test_other.py", "def test_a(): pass\n", expression)


@pytest.mark.parametrize("argument", ["test_other.py", "test_other.py::test_a"])
def test_a_file_named_on_the_command_line_is_always_collected(tmp_path: Path, argument: str) -> None:
    assert not _skipped(tmp_path / "test_other.py", "def test_a(): pass\n", args=(argument,))
