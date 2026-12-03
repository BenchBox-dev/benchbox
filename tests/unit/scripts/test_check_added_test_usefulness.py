from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_added_test_usefulness.py"
spec = importlib.util.spec_from_file_location("check_added_test_usefulness", SCRIPT)
assert spec is not None and spec.loader is not None
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)

EMPTY_TEST = "def test_{name}():\n    pass\n"
ASSERTING_TEST = "def test_{name}():\n    assert 1 + 1 == 2\n"


def _git(repo: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=env)


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["config", "commit.gpgsign", "false"],
    ):
        _git(root, *args)
    _write(root, "tests/__init__.py", "")
    _write(root, "tests/unit/test_old.py", EMPTY_TEST.format(name="legacy") + "\n\n" + ASSERTING_TEST.format(name="ok"))
    _commit(root, "base")
    _git(root, "branch", "base")
    return root


def _flagged(repo: Path) -> list[str]:
    return [f"{name}:{rule}" for name, rule in checker.added_violations(repo, "base")]


def test_pre_existing_violation_is_ignored_and_added_violation_is_flagged(repo: Path) -> None:
    _write(
        repo,
        "tests/unit/test_old.py",
        EMPTY_TEST.format(name="legacy")
        + "\n\n"
        + ASSERTING_TEST.format(name="ok")
        + "\n\n"
        + EMPTY_TEST.format(name="added_empty")
        + "\n\n"
        + ASSERTING_TEST.format(name="added_fine"),
    )
    _commit(repo, "change")

    assert _flagged(repo) == ["tests/unit/test_old.py::test_added_empty:S1"]


def test_new_file_counts_every_test_as_added(repo: Path) -> None:
    _write(
        repo,
        "tests/unit/test_new.py",
        """
        class TestThing:
            def test_empty(self):
                pass

            def test_tautology(self):
                assert True
        """,
    )
    _commit(repo, "add")

    assert _flagged(repo) == [
        "tests/unit/test_new.py::TestThing::test_empty:S1",
        "tests/unit/test_new.py::TestThing::test_tautology:S2",
    ]


def test_renamed_file_does_not_re_add_existing_tests(repo: Path) -> None:
    _git(repo, "mv", "tests/unit/test_old.py", "tests/unit/test_renamed.py")
    _commit(repo, "rename")

    assert _flagged(repo) == []


def test_renamed_file_flags_only_tests_added_with_the_rename(repo: Path) -> None:
    _git(repo, "mv", "tests/unit/test_old.py", "tests/unit/test_renamed.py")
    path = repo / "tests/unit/test_renamed.py"
    path.write_text(path.read_text(encoding="utf-8") + "\n\n" + EMPTY_TEST.format(name="extra"), encoding="utf-8")
    _commit(repo, "rename and add")

    assert _flagged(repo) == ["tests/unit/test_renamed.py::test_extra:S1"]


def test_non_test_modules_and_deleted_files_are_ignored(repo: Path) -> None:
    _write(repo, "tests/unit/helpers.py", EMPTY_TEST.format(name="helper_only"))
    _git(repo, "rm", "-q", "tests/unit/test_old.py")
    _commit(repo, "helpers")

    assert _flagged(repo) == []


def test_main_exits_one_naming_the_violation(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "tests/unit/test_new.py", EMPTY_TEST.format(name="empty"))
    _commit(repo, "add")

    assert checker.main(["--base-ref", "base", "--root", str(repo)]) == 1

    captured = capsys.readouterr()
    assert "tests/unit/test_new.py::test_empty: S1" in captured.out
    assert "1 added test(s)" in captured.err


def test_main_exits_zero_when_nothing_added_is_flagged(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "tests/unit/test_new.py", ASSERTING_TEST.format(name="fine"))
    _commit(repo, "add")

    assert checker.main(["--base-ref", "base", "--root", str(repo)]) == 0
    assert "No added test" in capsys.readouterr().out


def test_test_added_to_an_imported_mixin_is_flagged(repo: Path) -> None:
    _write(
        repo,
        "tests/mixins.py",
        """
        class SharedMixin:
            def test_existing(self):
                pass
        """,
    )
    _write(
        repo,
        "tests/unit/test_uses_mixin.py",
        """
        from tests.mixins import SharedMixin

        class TestUses(SharedMixin):
            def test_own(self):
                assert 1 + 1 == 2
        """,
    )
    _commit(repo, "mixin base")
    _git(repo, "branch", "-f", "base")
    _write(
        repo,
        "tests/mixins.py",
        """
        class SharedMixin:
            def test_existing(self):
                pass

            def test_added(self):
                pass
        """,
    )
    _commit(repo, "add to mixin")

    assert _flagged(repo) == ["tests/mixins.py::SharedMixin::test_added:S1"]


def test_imported_base_is_read_at_the_merge_base_not_the_working_tree(repo: Path) -> None:
    _write(repo, "tests/mixins.py", "class SharedMixin:\n    def test_inherited(self):\n        pass\n")
    _write(
        repo,
        "tests/unit/test_uses_mixin.py",
        "from tests.mixins import SharedMixin\n\n\nclass TestUses(SharedMixin):\n    pass\n",
    )
    _commit(repo, "mixin base")
    _git(repo, "branch", "-f", "base")
    _write(
        repo,
        "tests/mixins.py",
        "class SharedMixin:\n    def test_inherited(self):\n        pass\n\n    def test_new(self):\n        pass\n",
    )
    _write(
        repo,
        "tests/unit/test_uses_mixin.py",
        "from tests.mixins import SharedMixin\n\n\nclass TestUses(SharedMixin):\n    def test_other(self):\n        assert 1 + 1 == 2\n",
    )
    _commit(repo, "extend mixin and subclass")

    flagged = _flagged(repo)

    assert "tests/unit/test_uses_mixin.py::TestUses::test_new:S1" in flagged
    assert "tests/unit/test_uses_mixin.py::TestUses::test_inherited:S1" not in flagged


def test_unchanged_helper_module_methods_are_not_flagged(repo: Path) -> None:
    _write(repo, "tests/helpers.py", "class Mixin:\n    def test_old(self):\n        pass\n")
    _commit(repo, "helpers")
    _git(repo, "branch", "-f", "base")
    _write(
        repo,
        "tests/helpers.py",
        "class Mixin:\n    def test_old(self):\n        pass\n\n    def helper(self):\n        return 1\n",
    )
    _commit(repo, "touch helpers")

    assert _flagged(repo) == []


def test_helper_module_ignores_module_level_functions_and_flags_added_class_tests(repo: Path) -> None:
    _write(
        repo,
        "tests/helpers.py",
        "def test_loose():\n    pass\n\n\nclass Mixin:\n    def test_added(self):\n        assert 1 + 1 == 2\n\n    def test_bad(self):\n        pass\n",
    )
    _commit(repo, "helpers")

    assert _flagged(repo) == ["tests/helpers.py::Mixin::test_bad:S1"]
