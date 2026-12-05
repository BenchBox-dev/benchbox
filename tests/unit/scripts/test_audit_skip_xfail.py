from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from scripts import audit_skip_xfail as audit

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _sites(source: str) -> list[audit.Site]:
    sites = audit.scan_sites("tests/test_x.py", textwrap.dedent(source))
    assert sites is not None
    return sites


def _by_kind(source: str) -> dict[str, audit.Site]:
    return {site.kind: site for site in _sites(source)}


@pytest.mark.parametrize(
    ("decorator", "kind", "reason"),
    [
        ('@pytest.mark.skip("positional")', "mark.skip", "positional"),
        ('@pytest.mark.skip(reason="keyword")', "mark.skip", "keyword"),
        ('@pytest.mark.skipif(sys.platform == "win32", reason="keyword")', "mark.skipif", "keyword"),
        ('@pytest.mark.skipif(sys.platform == "win32", "positional")', "mark.skipif", "<none>"),
        ('@pytest.mark.xfail(reason="keyword")', "mark.xfail", "keyword"),
        ('@pytest.mark.xfail(True, "positional")', "mark.xfail", "<none>"),
        ('@pytest.mark.xfail("condition string")', "mark.xfail", "<none>"),
    ],
)
def test_marker_reason_follows_the_pytest_table(decorator: str, kind: str, reason: str) -> None:
    sites = _sites(f"import pytest\n\n{decorator}\ndef test_a():\n    pass\n")

    assert [(site.kind, site.reason, site.scope) for site in sites] == [(kind, reason, "test_a")]


@pytest.mark.parametrize("marker", ["skip", "skipif", "xfail"])
def test_bare_decorators_are_sites_without_a_reason(marker: str) -> None:
    sites = _sites(f"import pytest\n\n@pytest.mark.{marker}\ndef test_a():\n    pass\n")

    assert [(site.kind, site.reason) for site in sites] == [(f"mark.{marker}", "<none>")]


def test_inline_calls_take_the_first_positional_or_reason_keyword() -> None:
    sites = _sites(
        """
        import pytest

        def test_a():
            pytest.skip("positional")
            pytest.skip(reason="keyword")
            pytest.xfail("positional xfail")
            pytest.xfail(reason="keyword xfail")
            pytest.skip()
        """
    )

    assert [(site.kind, site.reason) for site in sites] == [
        ("pytest.skip", "positional"),
        ("pytest.skip", "keyword"),
        ("pytest.xfail", "positional xfail"),
        ("pytest.xfail", "keyword xfail"),
        ("pytest.skip", "<none>"),
    ]


def test_importorskip_is_a_dependency_skip_with_module_and_reason() -> None:
    sites = _sites(
        """
        import pytest

        duckdb = pytest.importorskip("duckdb")
        numpy = pytest.importorskip("numpy", reason="needs numpy")
        """
    )

    assert [(site.label, site.reason) for site in sites] == [
        (audit.DEPENDENCY_SKIP, "duckdb; reason=<none>"),
        (audit.DEPENDENCY_SKIP, "numpy; reason=needs numpy"),
    ]
    assert {site.kind for site in sites} == {"pytest.importorskip"}


def test_pytestmark_assignments_and_param_marks_are_sites() -> None:
    sites = _sites(
        """
        import pytest

        pytestmark = [pytest.mark.skip(reason="module"), pytest.mark.xfail]

        @pytest.mark.parametrize("v", [1, pytest.param(2, marks=pytest.mark.skipif(True, reason="param"))])
        def test_a(v):
            pass
        """
    )

    assert [(site.kind, site.reason, site.scope) for site in sites] == [
        ("mark.skip", "module", "<module>"),
        ("mark.xfail", "<none>", "<module>"),
        ("mark.skipif", "param", "test_a"),
    ]


def test_scope_is_the_qualified_enclosing_definition() -> None:
    sites = _sites(
        """
        import pytest

        class TestA:
            @pytest.mark.skip("m")
            def test_b(self):
                pytest.skip("inline")
        """
    )

    assert [site.scope for site in sites] == ["TestA.test_b", "TestA.test_b"]


def test_unrelated_calls_are_not_sites() -> None:
    assert _sites("import pytest\n\npytest.fixture()\nitem.skip('x')\nmark.parametrize('a', [1])\n") == []


def test_unparseable_source_is_not_scanned() -> None:
    assert audit.scan_sites("tests/test_x.py", "def (:\n") is None


def test_added_sites_ignore_shifted_unchanged_sites_and_report_duplicates() -> None:
    template = 'import pytest\n\n{pad}@pytest.mark.skip("same")\ndef test_a():\n    pass\n'
    base = _sites(template.format(pad=""))
    shifted = _sites(template.format(pad="X = 1\nY = 2\n\n"))
    duplicated = _sites(template.format(pad="") + '\n@pytest.mark.skip("same")\ndef test_a():\n    pass\n')

    assert audit.added_sites(base, shifted) == []
    assert [site.line for site in audit.added_sites(base, duplicated)] == [7]


def test_changed_reason_or_scope_is_a_new_site() -> None:
    base = _sites('import pytest\n\n@pytest.mark.skip("old")\ndef test_a():\n    pass\n')
    reworded = _sites('import pytest\n\n@pytest.mark.skip("new")\ndef test_a():\n    pass\n')
    renamed = _sites('import pytest\n\n@pytest.mark.skip("old")\ndef test_b():\n    pass\n')

    assert len(audit.added_sites(base, reworded)) == 1
    assert len(audit.added_sites(base, renamed)) == 1


def _git(repo: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, encoding="utf-8", errors="replace", env=env
    )
    return result.stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["config", "commit.gpgsign", "false"],
    ):
        _git(root, *args)
    monkeypatch.chdir(root)
    monkeypatch.delenv("BASE_REF", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return root


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["audit_skip_xfail.py", *args])
    return audit.main()


SKIPPED = 'import pytest\n\n@pytest.mark.skip("old")\ndef test_a():\n    pass\n'


def test_diff_mode_reports_only_sites_added_by_the_branch(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _write(repo, "tests/test_a.py", SKIPPED)
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    _write(
        repo,
        "tests/test_a.py",
        "import pytest\n\nX = 1\n\n" + SKIPPED.split("\n\n", 1)[1] + '\ndef test_b():\n    pytest.skip("inline")\n',
    )
    _write(repo, "tests/test_new.py", 'import pytest\n\nnp = pytest.importorskip("numpy")\n')
    _commit(repo, "feature")
    summary = tmp_path / "summary.md"

    code = _run(monkeypatch, "--base-ref", "main", "--summary", str(summary))

    out = capsys.readouterr().out.splitlines()
    assert code == 0
    assert len(out) == 2
    assert out[0].startswith("::warning file=tests/test_a.py,line=10,title=Added pytest.skip::")
    assert "pytest.skip in test_b: inline" in out[0]
    assert out[1].startswith("::warning file=tests/test_new.py,line=3,title=Added dependency skip::")
    text = summary.read_text(encoding="utf-8")
    assert "| `tests/test_new.py` | 3 | dependency skip (`pytest.importorskip`)" in text
    assert "numpy; reason=<none>" in text


def _merge_ref(repo: Path, pr_body: str, develop_body: str) -> None:
    _write(repo, "tests/test_a.py", "X = 1\n")
    _commit(repo, "base")
    _git(repo, "tag", "event-base")
    _git(repo, "checkout", "-q", "-b", "pr")
    _write(repo, "tests/test_pr.py", pr_body)
    _commit(repo, "pr")
    _git(repo, "checkout", "-q", "main")
    _write(repo, "tests/test_drift.py", develop_body)
    _commit(repo, "develop moved on")
    _git(repo, "checkout", "-q", "--detach", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge ref", "pr")


def test_develop_drift_is_not_charged_to_the_pull_request_on_a_merge_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _merge_ref(repo, "X = 2\n", SKIPPED)

    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    assert _run(monkeypatch, "--base-ref", "event-base") == 0
    assert "file=tests/test_drift.py" in capsys.readouterr().out
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert _run(monkeypatch, "--base-ref", "event-base") == 0
    assert capsys.readouterr().out == ""


def test_the_pull_requests_own_skip_is_still_reported_on_a_merge_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _merge_ref(repo, SKIPPED, "X = 2\n")

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert _run(monkeypatch, "--base-ref", "event-base") == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert out[0].startswith("::warning file=tests/test_pr.py,")


def test_renamed_file_keeps_its_existing_sites(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_old.py", SKIPPED)
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "tests" / "unit").mkdir()
    _git(repo, "mv", "tests/test_old.py", "tests/unit/test_moved.py")
    _commit(repo, "rename")

    assert _run(monkeypatch, "--base-ref", "main") == 0

    assert capsys.readouterr().out == ""


def test_renamed_file_reports_a_site_added_in_the_same_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_old.py", SKIPPED)
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "tests" / "unit").mkdir()
    _git(repo, "mv", "tests/test_old.py", "tests/unit/test_moved.py")
    _write(
        repo, "tests/unit/test_moved.py", SKIPPED + '\n@pytest.mark.xfail(reason="flaky")\ndef test_c():\n    pass\n'
    )
    _commit(repo, "rename and add")

    assert _run(monkeypatch, "--base-ref", "main") == 0

    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert out[0].startswith("::warning file=tests/unit/test_moved.py,line=7,title=Added mark.xfail::")


def test_missing_base_ref_warns_and_exits_zero(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _write(repo, "tests/test_a.py", SKIPPED)
    _commit(repo, "base")
    summary = tmp_path / "summary.md"

    code = _run(monkeypatch, "--base-ref", "no-such-ref", "--summary", str(summary))

    out = capsys.readouterr().out
    assert code == 0
    assert out.startswith("::warning title=Skip site report incomplete::")
    assert "no-such-ref" in out
    assert "Report incomplete" in summary.read_text(encoding="utf-8")


def test_base_ref_defaults_to_the_environment(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_a.py", "X = 1\n")
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    _write(repo, "tests/test_a.py", SKIPPED)
    _commit(repo, "feature")
    monkeypatch.setenv("BASE_REF", "main")

    assert _run(monkeypatch, "--base-ref") == 0

    assert capsys.readouterr().out.startswith("::warning file=tests/test_a.py,line=3,title=Added mark.skip::")


def test_full_tree_csv_mode_is_unchanged(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_a.py", SKIPPED + '\ndef test_b():\n    pytest.skip("inline")\n')

    assert _run(monkeypatch, "--root", "tests") == 0

    rows = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    assert rows == [
        ["file", "line", "marker_type", "condition", "reason"],
        ["tests/test_a.py", "3", "mark.skip", "'old'", "<none>"],
        ["tests/test_a.py", "8", "pytest.skip", "", "'inline'"],
    ]
