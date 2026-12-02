from __future__ import annotations

import json
import textwrap
from datetime import date
from pathlib import Path

import pytest

from tests.usefulness_policy import (
    INVENTORY_RATIONALE,
    OWNER,
    UsefulnessAnalyzer,
    allowlist_errors,
    find_violations,
    inventory_errors,
    load_frozen_inventory,
    parse_tree,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROOT = Path(__file__).resolve().parents[2]
TESTS_ROOT = ROOT / "tests"
ALLOWLIST = ROOT / "quality" / "test-assertion-allowlist.json"
FROZEN_INVENTORY = ROOT / "quality" / "test-assertion-inventory.json"
WHERE = ALLOWLIST.relative_to(ROOT).as_posix()
FROZEN_WHERE = FROZEN_INVENTORY.relative_to(ROOT).as_posix()
TODAY = date(2026, 1, 1)


def _violations(tmp_path: Path, source: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "__init__.py").write_text("", encoding="utf-8")
    for name, text in (extra or {}).items():
        (tests / name).write_text(textwrap.dedent(text), encoding="utf-8")
    module = tests / "test_sample.py"
    module.write_text(textwrap.dedent(source), encoding="utf-8")
    tree = parse_tree(module)
    assert tree is not None
    analyzer = UsefulnessAnalyzer(tmp_path)
    return {name.split("::", 1)[1]: rule for name, rule in find_violations(module, tree, analyzer, tmp_path)}


def _flagged_rule(tmp_path: Path, body: str) -> str | None:
    source = "import pytest\n\n\nclass Thing:\n    pass\n\n\ndef test_case():\n" + textwrap.indent(
        textwrap.dedent(body), "    "
    )
    return _violations(tmp_path, source).get("test_case")


def test_asserting_calls_in_decorators_and_defaults_do_not_count(tmp_path: Path) -> None:
    source = """
        import pytest

        def check_ready():
            return True

        @pytest.mark.skipif(not check_ready(), reason="x")
        def test_decorated(value=check_ready()):
            value
    """
    assert _violations(tmp_path, source) == {"test_decorated": "S1"}


@pytest.mark.parametrize(
    "body",
    [
        "x = 1\n",
        "pass\n",
        "Thing()\n",
        "import_value = 1\nprint(import_value)\n",
        "def helper():\n    return 1\nhelper()\n",
        "mock = object()\nmock.called\n",
    ],
)
def test_assertion_free_body_is_flagged(tmp_path: Path, body: str) -> None:
    assert _flagged_rule(tmp_path, body) == "S1"


@pytest.mark.parametrize(
    "body",
    [
        "assert 1 + 1 == 2\n",
        "with pytest.raises(ValueError):\n    int('x')\n",
        "with pytest.warns(UserWarning):\n    pass\n",
        "pytest.fail('no')\n",
        "with pytest.deprecated_call():\n    pass\n",
        "mock = object()\nmock.assert_called_once()\n",
        "np.testing.assert_array_equal([1], [1])\n",
        "raise AssertionError('no')\n",
        "raise AssertionError\n",
        "check_output()\n",
        "verify_rows()\n",
        "validate_schema()\n",
        "ensure_ready()\n",
        "expect_rows()\n",
        "require_driver()\n",
        "obj.verify_line()\n",
    ],
)
def test_asserting_forms_are_not_flagged(tmp_path: Path, body: str) -> None:
    assert _flagged_rule(tmp_path, body) is None


def test_same_module_helper_assertion_counts(tmp_path: Path) -> None:
    source = """
        def _check_done(value):
            assert value

        def test_uses_helper():
            _check_done(1)
    """
    assert _violations(tmp_path, source) == {}


def test_self_method_helper_assertion_counts_including_base_class(tmp_path: Path) -> None:
    source = """
        class Base:
            def _confirm(self):
                assert True is not False

        class TestThing(Base):
            def test_uses_method(self):
                self._confirm()
    """
    assert _violations(tmp_path, source) == {}


def test_imported_tests_helper_assertion_counts(tmp_path: Path) -> None:
    source = """
        from tests.helpers import confirm

        def test_uses_import():
            confirm()
    """
    helpers = """
        def confirm():
            assert 1 == 1
    """
    assert _violations(tmp_path, source, {"helpers.py": helpers}) == {}


def test_helper_without_assertion_does_not_exempt(tmp_path: Path) -> None:
    source = """
        from tests.helpers import prepare

        def _local():
            return 1

        def test_uses_helpers():
            prepare()
            _local()
    """
    helpers = """
        def prepare():
            return 2
    """
    assert _violations(tmp_path, source, {"helpers.py": helpers}) == {"test_uses_helpers": "S1"}


def test_helper_chain_is_followed_to_depth_four_only(tmp_path: Path) -> None:
    def chain(links: int) -> str:
        lines = ["def link0():", "    assert 1 == 1", ""]
        for index in range(1, links + 1):
            lines += [f"def link{index}():", f"    link{index - 1}()", ""]
        lines += ["def test_chain():", f"    link{links}()"]
        return "\n".join(lines)

    assert _violations(tmp_path, chain(3)) == {}
    assert _violations(tmp_path, chain(5)) == {"test_chain": "S1"}


@pytest.mark.parametrize(
    "assertion",
    [
        "assert True",
        "assert 1",
        "assert 'text'",
        "assert f'text {value}'",
        "assert [1]",
        "assert value or True",
        "assert value or 'yes'",
        "assert value == value",
        "assert value.attr is value.attr",
        "assert value >= value",
        "assert value <= value",
        "assert len(items) >= 0",
        "assert isinstance(Thing(), Thing)",
        "assert Thing() is not None",
    ],
)
def test_tautology_forms_are_flagged(tmp_path: Path, assertion: str) -> None:
    body = f"value = 1\nitems = [1]\n{assertion}\n"
    assert _flagged_rule(tmp_path, body) == "S2"


@pytest.mark.parametrize(
    "assertion",
    [
        "assert make() == make()",
        "assert make() is make()",
        "assert value == other",
        "assert value or other",
        "assert len(items) >= 1",
        "assert isinstance(value, Thing)",
        "assert value is not None",
        "assert value",
        "assert make() is not None",
    ],
)
def test_excluded_forms_are_not_flagged(tmp_path: Path, assertion: str) -> None:
    body = f"value = make()\nother = 2\nitems = [1]\n{assertion}\n"
    source = "def make():\n    return object()\n\n\ndef test_case():\n" + textwrap.indent(body, "    ")
    class_source = "class Thing:\n    pass\n\n\n" + source
    assert _violations(tmp_path, class_source) == {}


@pytest.mark.parametrize(
    "assertion",
    ["assert thing is not None", "assert isinstance(thing, Thing)", "assert thing"],
)
def test_constructed_value_only_assertions_are_flagged(tmp_path: Path, assertion: str) -> None:
    body = f"thing = Thing()\n{assertion}\n"
    assert _flagged_rule(tmp_path, body) == "S2"


@pytest.mark.parametrize(
    "body",
    [
        "thing = Thing()\nassert thing is not None\nassert thing.attr == 1\n",
        "thing = Thing()\nthing = Thing()\nassert thing\n",
        "thing = make()\nassert thing is not None\n",
        "thing = Thing()\nassert isinstance(thing, Other)\n",
    ],
)
def test_constructed_value_rule_needs_every_assert_and_single_binding(tmp_path: Path, body: str) -> None:
    source = (
        "class Thing:\n    attr = 1\n\n\nclass Other:\n    pass\n\n\ndef make():\n    return Other()\n\n\n"
        "def test_case():\n" + textwrap.indent(body, "    ")
    )
    assert _violations(tmp_path, source) == {}


def test_class_methods_are_named_with_their_class(tmp_path: Path) -> None:
    source = """
        class TestThing:
            def test_nothing(self):
                pass
    """
    assert _violations(tmp_path, source) == {"TestThing::test_nothing": "S1"}


def test_nested_test_classes_are_checked_and_named_with_every_class(tmp_path: Path) -> None:
    source = """
        class TestOuter:
            class TestInner:
                def test_nothing(self):
                    pass
    """
    assert _violations(tmp_path, source) == {"TestOuter::TestInner::test_nothing": "S1"}


@pytest.mark.parametrize("call", ["checksum(data)\n", "checkpoint()\n", "expected_rows()\n", "verifyx()\n"])
def test_names_that_only_start_with_an_asserting_word_do_not_count(tmp_path: Path, call: str) -> None:
    assert _flagged_rule(tmp_path, call) == "S1"


@pytest.mark.parametrize("call", ["check(data)\n", "verify_rows(data)\n", "validator.validate_schema(rows)\n"])
def test_whole_word_asserting_names_count(tmp_path: Path, call: str) -> None:
    assert _flagged_rule(tmp_path, call) is None


def _entry(name: str, rule: str = "S1", **overrides: str) -> dict[str, str]:
    entry = {"name": name, "rule": rule, "owner": OWNER, "rationale": INVENTORY_RATIONALE.get(rule, "x")}
    entry.update(overrides)
    return entry


def test_unregistered_violation_fails_naming_test_and_allowlist() -> None:
    errors = allowlist_errors({("tests/unit/test_x.py::test_a", "S1")}, [], TODAY, WHERE)

    assert len(errors) == 1
    assert "tests/unit/test_x.py::test_a" in errors[0]
    assert "S1" in errors[0]
    assert WHERE in errors[0]


def test_stale_entry_fails() -> None:
    errors = allowlist_errors(set(), [_entry("tests/unit/test_x.py::test_a")], TODAY, WHERE)

    assert len(errors) == 1
    assert "no longer violates" in errors[0]


def test_entry_is_matched_by_name_and_rule() -> None:
    entries = [_entry("tests/unit/test_x.py::test_a", "S1")]

    errors = allowlist_errors({("tests/unit/test_x.py::test_a", "S2")}, entries, TODAY, WHERE)

    assert len(errors) == 2


def test_registered_inventory_entry_without_expiry_passes() -> None:
    entries = [_entry("tests/unit/test_x.py::test_a"), _entry("tests/unit/test_x.py::test_b", "S2")]
    found = {("tests/unit/test_x.py::test_a", "S1"), ("tests/unit/test_x.py::test_b", "S2")}

    assert allowlist_errors(found, entries, TODAY, WHERE) == []


def test_new_entry_without_expiry_fails() -> None:
    entries = [_entry("tests/unit/test_x.py::test_a", rationale="needs a fixture that does not exist yet")]

    errors = allowlist_errors({("tests/unit/test_x.py::test_a", "S1")}, entries, TODAY, WHERE)

    assert len(errors) == 1
    assert "needs an expiry" in errors[0]


def test_new_entry_copying_the_inventory_rationale_is_not_in_the_frozen_inventory() -> None:
    frozen = {("tests/unit/test_x.py::test_a", "S1")}
    inventory = [_entry("tests/unit/test_x.py::test_a")]
    swapped = [_entry("tests/unit/test_x.py::test_new")]
    dated = [*inventory, _entry("tests/unit/test_x.py::test_new", expiry="2026-06-01")]

    assert inventory_errors(inventory, frozen, WHERE, FROZEN_WHERE) == []
    assert inventory_errors(dated, frozen, WHERE, FROZEN_WHERE) == []
    errors = inventory_errors([*inventory, *swapped], frozen, WHERE, FROZEN_WHERE)
    assert len(errors) == 1
    assert "tests/unit/test_x.py::test_new" in errors[0]
    assert "not in the pre-rule inventory" in errors[0]


def test_a_fixed_test_must_leave_the_frozen_inventory() -> None:
    frozen = {("tests/unit/test_x.py::test_a", "S1"), ("tests/unit/test_x.py::test_b", "S1")}
    remaining = [_entry("tests/unit/test_x.py::test_b")]

    errors = inventory_errors(remaining, frozen, WHERE, FROZEN_WHERE)

    assert len(errors) == 1
    assert "tests/unit/test_x.py::test_a" in errors[0]
    assert "only shrinks" in errors[0]


def test_new_entry_with_future_expiry_passes_and_past_expiry_fails() -> None:
    name = "tests/unit/test_x.py::test_a"
    found = {(name, "S1")}

    future = [_entry(name, rationale="waiting on a fixture", expiry="2026-06-01")]
    past = [_entry(name, rationale="waiting on a fixture", expiry="2025-06-01")]

    assert allowlist_errors(found, future, TODAY, WHERE) == []
    errors = allowlist_errors(found, past, TODAY, WHERE)
    assert len(errors) == 1
    assert "expired" in errors[0]


def test_entry_needs_owner_rule_and_rationale() -> None:
    name = "tests/unit/test_x.py::test_a"
    found = {(name, "S1")}

    assert "missing rationale" in allowlist_errors(found, [_entry(name, rationale="")], TODAY, WHERE)[0]
    assert "owner must be" in allowlist_errors(found, [_entry(name, owner="someone")], TODAY, WHERE)[0]
    assert any("rule must be" in error for error in allowlist_errors(found, [_entry(name, rule="S9")], TODAY, WHERE))


def test_fixtures_named_like_benchmarks_are_not_tests(tmp_path: Path) -> None:
    source = """
        import pytest

        @pytest.fixture
        def benchmark_instance():
            return 1

        @pytest.fixture(scope="module")
        def benchmark_other():
            return 2

        def benchmark_real():
            pass
    """
    assert _violations(tmp_path, source) == {"benchmark_real": "S1"}


def test_inherited_test_methods_are_checked_under_the_subclass(tmp_path: Path) -> None:
    source = """
        from tests.mixins import SharedMixin

        class LocalBase:
            def test_local_inherited(self):
                pass

            def test_overridden(self):
                pass

        class TestSub(SharedMixin, LocalBase):
            def test_overridden(self):
                assert True is not False

            def _confirm(self):
                assert 1 == 1

        class Helper:
            def test_not_collected(self):
                pass
    """
    mixins = """
        class SharedMixin:
            def test_mixin_inherited(self):
                pass

            def test_mixin_asserting(self):
                self._confirm()
    """
    assert _violations(tmp_path, source, {"mixins.py": mixins}) == {
        "TestSub::test_mixin_inherited": "S1",
        "TestSub::test_local_inherited": "S1",
    }


def discover_usefulness_violations() -> set[tuple[str, str]]:
    analyzer = UsefulnessAnalyzer(ROOT)
    found: set[tuple[str, str]] = set()
    for path in sorted(set(TESTS_ROOT.rglob("test_*.py")) | set(TESTS_ROOT.rglob("*_test.py"))):
        tree = parse_tree(path)
        if tree is not None:
            found.update(find_violations(path, tree, analyzer, ROOT))
    return found


def test_tests_are_not_assertion_free_or_tautological_beyond_the_allowlist() -> None:
    entries = json.loads(ALLOWLIST.read_text(encoding="utf-8"))["tests"]

    errors = allowlist_errors(discover_usefulness_violations(), entries, date.today(), WHERE)
    errors += inventory_errors(entries, load_frozen_inventory(FROZEN_INVENTORY), WHERE, FROZEN_WHERE)

    assert not errors, "\n".join(errors[:50]) + (f"\n... {len(errors) - 50} more" if len(errors) > 50 else "")
