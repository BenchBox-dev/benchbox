from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from tests.usefulness_policy import UsefulnessAnalyzer, find_violations, parse_tree

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
        "_prepare_x()\n",
        "obj._load_rows()\n",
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
        "_validate_x()\n",
        "obj._check_rows()\n",
        "__require_driver()\n",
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
            assert 1 + 1 == 2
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
        lines = ["def link0():", "    assert 1 + 1 == 2", ""]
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
                assert 1 + 1 == 2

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


def test_nested_def_assertion_counts_only_when_called_or_referenced(tmp_path: Path) -> None:
    source = """
        def test_never_used():
            def inner():
                assert 1 + 1 == 2

        def test_called():
            def inner():
                assert 1 + 1 == 2
            inner()

        def test_passed(monkeypatch):
            def fake():
                assert 1 + 1 == 2
            monkeypatch.setattr("os.getcwd", fake)

        def test_returned_chain():
            def first():
                assert 1 + 1 == 2
            def second():
                first()
            callbacks = [second]

        def test_nested_class_unused():
            class Fake:
                def run(self):
                    assert 1 + 1 == 2

        def test_nested_class_used():
            class Fake:
                def run(self):
                    assert 1 + 1 == 2
            Fake().run()

        def test_lambda_callback(monkeypatch):
            monkeypatch.setattr("os.getcwd", lambda: check_now())

        def test_dead_lambda():
            lambda: check_now()
    """
    assert _violations(tmp_path, source) == {
        "test_never_used": "S1",
        "test_nested_class_unused": "S1",
        "test_dead_lambda": "S1",
    }


@pytest.mark.parametrize(
    "body",
    [
        "try:\n    assert run() == 1\nexcept Exception:\n    pass\n",
        "try:\n    assert run() == 1\nexcept:\n    pass\n",
        "try:\n    assert run() == 1\nexcept (ValueError, AssertionError):\n    print('x')\n",
        "try:\n    assert run() == 1\nexcept ImportError:\n    raise\nexcept Exception as exc:\n    pytest.skip(str(exc))\n",
        "try:\n    pytest.fail('x')\nexcept BaseException:\n    pass\n",
        "try:\n    self.fail('x')\nexcept Exception:\n    pass\n",
        "def confirm():\n    assert run() == 1\ntry:\n    confirm()\nexcept Exception:\n    pass\n",
        "def inner():\n    assert run() == 1\ndef outer():\n    inner()\ntry:\n    outer()\nexcept Exception:\n    pass\n",
        "for item in run():\n    try:\n        mock.assert_called_once()\n    except Exception:\n        continue\n",
        "def boom():\n    raise ValueError\ntry:\n    assert run(boom) == 1\nexcept Exception:\n    pass\n",
        "def note():\n    print('x')\ntry:\n    assert run() == 1\nexcept Exception:\n    note()\n",
    ],
)
def test_swallowed_assertions_are_flagged(tmp_path: Path, body: str) -> None:
    assert _flagged_rule(tmp_path, body) == "S3"


@pytest.mark.parametrize(
    "body",
    [
        "try:\n    run()\n    pytest.fail('still there')\nexcept Exception:\n    pass\n",
        "try:\n    with pytest.raises(ValueError):\n        run()\nexcept Exception:\n    pass\n",
        "try:\n    assert run() == 1\nexcept ValueError:\n    pass\n",
        "try:\n    assert run() == 1\nexcept Exception as exc:\n    if 'dsdgen' in str(exc):\n        pytest.skip('x')\n    raise\n",
        "try:\n    assert run() == 1\nexcept Exception as exc:\n    pytest.fail(str(exc))\n",
        "try:\n    assert run() == 1\nexcept Exception as exc:\n    pt.fail(str(exc))\n",
        "try:\n    value = run()\nexcept Exception:\n    value = None\nassert value == 1\n",
        "try:\n    assert run() == 1\nexcept Exception:\n    pass\nassert run() == 2\n",
        "try:\n    value = run()\nexcept Exception:\n    pass\nelse:\n    assert value == 1\n",
        "try:\n    assert run() == 1\nfinally:\n    close()\n",
        "def abort():\n    raise RuntimeError\ntry:\n    assert run() == 1\nexcept Exception:\n    abort()\n",
        "try:\n    def confirm():\n        assert run() == 1\nexcept Exception:\n    pass\nconfirm()\n",
        "def confirm():\n    assert run() == 1\ntry:\n    confirm()\nexcept Exception:\n    pass\nconfirm()\n",
        "errors = []\ntry:\n    assert run() == 1\nexcept Exception as exc:\n    errors.append(exc)\nif errors:\n    raise errors[0]\n",
    ],
)
def test_assertions_that_can_still_fail_are_not_flagged(tmp_path: Path, body: str) -> None:
    assert _flagged_rule(tmp_path, body) is None


def test_helper_that_fails_outside_exception_is_not_flagged(tmp_path: Path) -> None:
    source = """
        import pytest

        def refuse():
            pytest.fail("still there")

        def test_refused():
            try:
                refuse()
            except Exception:
                pass

        def test_swallowed():
            try:
                refuse()
            except BaseException:
                pass
    """
    assert _violations(tmp_path, source) == {"test_swallowed": "S3"}


def test_handler_that_raises_through_a_helper_is_not_flagged(tmp_path: Path) -> None:
    source = """
        def abort(error):
            raise RuntimeError("wrong result") from error

        def note(error):
            print(error)

        def test_aborts():
            try:
                assert run() == 1
            except Exception as error:
                abort(error)

        def test_notes():
            try:
                assert run() == 1
            except Exception as error:
                note(error)
    """
    assert _violations(tmp_path, source) == {"test_notes": "S3"}


def test_helper_that_swallows_its_own_assertions_is_flagged(tmp_path: Path) -> None:
    source = """
        def quiet():
            try:
                assert run() == 1
            except Exception:
                pass

        def through():
            quiet()

        def check_quiet():
            quiet()

        def test_named_check():
            check_quiet()

        def test_quiet():
            quiet()

        def test_through():
            through()

        def test_checked():
            quiet()
            assert run() == 2
    """
    assert _violations(tmp_path, source) == {"test_named_check": "S3", "test_quiet": "S3", "test_through": "S3"}


def test_helper_called_outside_the_try_keeps_the_test_useful(tmp_path: Path) -> None:
    source = """
        def confirm():
            assert 1 + 1 == 2

        def test_swallowed():
            try:
                confirm()
            except Exception:
                pass

        def test_checked():
            try:
                confirm()
            except Exception:
                pass
            confirm()
    """
    assert _violations(tmp_path, source) == {"test_swallowed": "S3"}


def test_tautology_in_an_unused_nested_def_is_ignored(tmp_path: Path) -> None:
    source = """
        def test_real():
            def inner():
                assert True
            assert 1 + 1 == 2
    """
    assert _violations(tmp_path, source) == {}
