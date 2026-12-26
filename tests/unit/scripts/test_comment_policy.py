from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import check_comment_policy
import pytest
import run_comment_policy as policy_runner
import yaml
from check_comment_cleanup_scope import load_approved_external, load_approved_hashes
from check_comment_policy import (
    allowed,
    check_ratchet,
    counted_exceptions,
    expired_policy_findings,
    expiring_policy_warnings,
    load_policy,
    main,
    scan_sources,
    source_paths,
)
from comment_payloads import stdin_language
from comment_syntax import Finding, language, python_findings, scan, source_language, sql_comments
from run_comment_policy import TRUSTED_FILES, parser_environment, resolve_base

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROOT = Path(__file__).resolve().parents[3]
DEVELOPMENT_TREE = (ROOT / "_project/decisions").is_dir()
RELEASE_TREE_SKIP = "_project scripts are not in this checkout (release tree)"
EMPTY_POLICY = {"version": 1, "external": [], "exceptions": []}


def policy(**changes: object) -> dict:
    return {**deepcopy(EMPTY_POLICY), **changes}


@pytest.mark.parametrize(
    "source,kind,symbol",
    [
        ('"module prose"\n', "docstring", ""),
        ('class C:\n    "class prose"\n', "docstring", "C"),
        ('async def f():\n    "function prose"\n', "docstring", "f"),
        ('def f():\n    x = 1\n    "inert prose"\n', "docstring", "f"),
        ('def f():\n    "a" "b"\n', "docstring", "f"),
        ('f.__doc__ = "prose"\n', "runtime-docstring", ""),
        ('__doc__ = "prose"\n', "runtime-docstring", ""),
        ('f.__doc__: str = "prose"\n', "runtime-docstring", ""),
        ('setattr(f, "__doc__", "prose")\n', "runtime-docstring", ""),
        ('f.__dict__["__doc__"] = "prose"\n', "runtime-docstring", ""),
        ("def f():\n    return 1 # explanation\n", "comment", "f"),
    ],
)
def test_python_prohibited_forms(source: str, kind: str, symbol: str) -> None:
    findings = python_findings("a.py", source)
    assert [(f.kind, f.symbol) for f in findings] == [(kind, symbol)]


def test_python_strings_help_and_reads_are_data() -> None:
    assert not python_findings("a.py", 'help = "# useful help"\nx = f.__doc__\n')


def test_runtime_assignment_payload_is_part_of_identity() -> None:
    before = python_findings("a.py", 'f.__doc__ = "before"')
    after = python_findings("a.py", 'f.__doc__ = "after"')
    assert {f.identity for f in after}.isdisjoint(f.identity for f in before)


@pytest.mark.parametrize("source", ["def broken(", '"unterminated', "if True:\n"])
def test_python_syntax_failure_is_visible(source: str) -> None:
    assert scan("a.py", source, "python")[0].kind == "coverage-error"


@pytest.mark.parametrize(
    "source,expected",
    [
        ("SELECT '-- payload', \"-- name\", `#name`, [--name], $$--data$$; -- comment", ["-- comment"]),
        ("SELECT $tag$/*payload*/$tag$; /* outer /* inner */ end */", ["/* outer /* inner */ end */"]),
        ("SELECT 1 # comment", ["# comment"]),
        ("SELECT 'it''s -- data';", []),
    ],
)
def test_sql_literals_and_nested_comments(source: str, expected: list[str]) -> None:
    assert [text for _, text in sql_comments(source, "tsql")] == expected


@pytest.mark.parametrize("source", ["SELECT 'unterminated", "SELECT $$unterminated", "/* unterminated"])
def test_sql_unterminated_constructs_fail(source: str) -> None:
    assert scan("a.sql", source, "sql")[0].kind == "coverage-error"


@pytest.mark.parametrize(
    "lang,source,text",
    [
        ("bash", "cat <<'EOF'\n# payload\nEOF\necho x#data\n# explanation\n", "# explanation"),
        ("yaml", "value: |\n  # payload\n# explanation\n", "# explanation"),
        ("toml", 'value = "# payload"\n# explanation\n', "# explanation"),
        ("css", 'a { content: "/*payload*/"; } /* explanation */', "/* explanation */"),
        ("html", '<p title="<!--payload-->">value</p><!-- explanation -->', "<!-- explanation -->"),
        ("make", "name := value\n# explanation\n", "# explanation"),
        ("docker", "FROM python:3.11\n# explanation\n", "# explanation"),
    ],
)
def test_lexers_preserve_data_and_find_comments(lang: str, source: str, text: str) -> None:
    findings = scan("a", source, lang)
    assert [(f.kind, f.text) for f in findings] == [("comment", text)]


def test_yaml_run_and_notebook_cells() -> None:
    findings = scan("ci.yml", "run: |\n  echo ok\n  # explanation\n", "yaml")
    assert [(f.kind, f.text) for f in findings] == [("comment", "# explanation")]
    source = json.dumps({"cells": [{"id": "stable", "cell_type": "code", "source": ["# explanation\n"]}]})
    assert scan("a.ipynb", source, "notebook")[0].symbol == "cell:stable:"


def test_executable_examples_and_unknown_languages() -> None:
    assert scan("docs/a.md", "```python\n# explanation\n```\n", "examples")[0].line == 2
    assert scan("docs/a.md", "```unknown-runtime\ncode\n```\n", "examples")[0].kind == "coverage-error"
    assert not scan("docs/a.md", "```text\n# prose\n```\n", "examples")


def exception(text: str = "# noqa: F401", **changes: str) -> dict:
    return {
        "path": "a.py",
        "symbol": "",
        "text": text,
        "kind": "directive",
        "consumer": "pyproject.toml",
        "necessity": "The import is an intentionally exported compatibility name.",
        "alternative": "Replacing the public export would break callers.",
        "owner": "maintainers",
        "removal": "Remove when the export is retired.",
        "expires": (date.today() + timedelta(days=90)).isoformat(),
        **changes,
    }


@pytest.mark.parametrize("text", ["# noqa: F401 - explanation", "# noqa", "# type: ignore", "# why this is needed"])
def test_directive_grammar_rejects_narrative_and_blanket_suppressions(text: str) -> None:
    with pytest.raises(ValueError):
        load_policy(json.dumps(policy(exceptions=[exception(text)])).encode())


def test_valid_directive_needs_exact_registry_identity() -> None:
    registered = load_policy(json.dumps(policy(exceptions=[exception()])).encode())
    finding = Finding("a.py", 20, "comment", "# noqa: F401")
    assert allowed(finding, registered, "")
    assert not allowed(finding, policy(), "")
    assert not allowed(Finding("other.py", 20, "comment", finding.text), registered, "")
    assert not allowed(Finding("a.py", 20, "comment", finding.text, "different"), registered, "")


def test_expired_directive_is_reported_and_does_not_allow_source() -> None:
    registered = load_policy(json.dumps(policy(exceptions=[exception(expires="2000-01-01")])).encode())
    finding = Finding("a.py", 1, "comment", "# noqa: F401")
    policy_findings = expired_policy_findings(registered)
    assert json.loads(json.dumps(registered)) == registered
    assert [finding.kind for finding in policy_findings] == ["policy-error"]
    assert check_comment_policy.exit_status("strict", registered, policy_findings) == 1
    assert check_comment_policy.exit_status("report", registered, policy_findings) == 0
    assert (
        check_comment_policy.exit_status("strict", policy(enforcement="advisory"), policy_findings, compared=True) == 0
    )
    assert check_comment_policy.exit_status("strict", policy(enforcement="advisory"), policy_findings) == 1
    assert (
        check_comment_policy.exit_status(
            "strict", policy(enforcement="advisory"), policy_findings, compared=True, policy_owner_failure=True
        )
        == 1
    )
    assert not allowed(finding, registered, "# noqa: F401\n")


def test_malformed_exception_still_fails_configuration_validation() -> None:
    with pytest.raises(ValueError):
        load_policy(json.dumps(policy(exceptions=[exception(kind="explanation")])).encode())


@pytest.mark.parametrize(
    "line,text,accepted",
    [
        (1, "#!/usr/bin/env python3", True),
        (2, "#!/usr/bin/env python3", False),
        (1, "#!/usr/bin/env python3 # explanation", False),
        (1, "# coding: utf-8", False),
        (1, "# coding: latin-1", True),
        (3, "# coding: latin-1", False),
    ],
)
def test_structural_directive_positions(line: int, text: str, accepted: bool) -> None:
    assert allowed(Finding("a.py", line, "comment", text), policy(), "\n") is accepted


def test_policy_cannot_widen_external_scopes() -> None:
    entry = {"path": "benchbox/", "owner": "fake", "provenance": "a.md"}
    with pytest.raises(ValueError):
        check_ratchet(policy(external=[entry]), policy())


APPROVED_ENTRY = {"path": "_sources/tpc-di/", "owner": "TPC", "provenance": "_sources/README.md"}
APPROVED_LIST = {"version": 1, "paths": ["benchbox/_binaries/tpc-di/", "_sources/tpc-di/"]}


def test_ratchet_accepts_an_added_external_entry_on_the_approved_list() -> None:
    approved = load_approved_external(json.dumps(APPROVED_LIST).encode())
    check_ratchet(policy(external=[APPROVED_ENTRY]), policy(), approved)


@pytest.mark.parametrize(
    "path", ["_sources/tpc-h/", "_sources/", "_sources/tpc-di/sub/", "_sources/tpc-di", "benchbox/"]
)
def test_ratchet_rejects_an_added_external_entry_off_the_approved_list(path: str) -> None:
    approved = load_approved_external(json.dumps(APPROVED_LIST).encode())
    with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
        check_ratchet(policy(external=[{**APPROVED_ENTRY, "path": path}]), policy(), approved)


@pytest.mark.parametrize(
    "raw",
    [
        b"[]",
        b'{"version": 2, "paths": []}',
        b'{"version": 1, "paths": [], "extra": 1}',
        b'{"version": 1, "paths": ["benchbox/"]}',
        b'{"version": 1, "paths": ["a/b"]}',
        b'{"version": 1, "paths": ["../a/b/"]}',
        b'{"version": 1, "paths": ["a/*/"]}',
        b'{"version": 1, "paths": ["a/b/", "a/b/"]}',
    ],
)
def test_approved_external_list_is_validated(raw: bytes) -> None:
    with pytest.raises(ValueError):
        load_approved_external(raw)


def test_missing_approved_external_list_approves_nothing() -> None:
    assert load_approved_external(None) == frozenset()


def test_committed_approved_external_list_holds_only_the_tpc_di_paths() -> None:
    committed = load_approved_external((ROOT / "quality/comment-policy-approved-external.json").read_bytes())
    assert committed == {"benchbox/_binaries/tpc-di/", "_sources/tpc-di/"}


def test_ratchet_does_not_let_an_approved_path_change_an_existing_entry() -> None:
    approved = load_approved_external(json.dumps(APPROVED_LIST).encode())
    for change in ({"owner": "someone"}, {"provenance": "a.md"}):
        with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
            check_ratchet(policy(external=[{**APPROVED_ENTRY, **change}]), policy(external=[APPROVED_ENTRY]), approved)
    check_ratchet(policy(external=[APPROVED_ENTRY]), policy(external=[APPROVED_ENTRY]), approved)


def test_a_new_commented_file_under_an_external_path_is_reported() -> None:
    sources = {"_sources/tpc-di/appendix.sql": b"-- note\nSELECT 1;\n"}
    effective = {**policy(external=[APPROVED_ENTRY]), "external_members": set()}
    assert [finding.path for finding in scan_sources(ROOT, sources, effective)] == ["_sources/tpc-di/appendix.sql"]


COMMENTED_SQL = b"-- note\nSELECT 1;\n"
COMMENTED_SQL_SHA = hashlib.sha256(COMMENTED_SQL).hexdigest()


@pytest.mark.parametrize(
    "raw",
    [
        b"[]",
        b'{"version": 1}',
        b'{"version": 1, "files": [{"sha256": "ab"}]}',
        b'{"version": 1, "files": [{"sha256": "AB", "label": "a"}]}',
        b'{"version": 1, "files": [{"sha256": "%s", "label": ""}]}' % (b"a" * 64),
        b'{"version": 1, "files": [{"sha256": "%s", "label": "a"}, {"sha256": "%s", "label": "a"}]}'
        % (b"a" * 64, b"b" * 64),
    ],
)
def test_approved_hash_manifest_is_validated(raw: bytes) -> None:
    with pytest.raises(ValueError):
        load_approved_hashes(raw)


def test_committed_hash_manifest_is_well_formed() -> None:
    raw = (ROOT / "quality/comment-policy-approved-external-hashes.json").read_bytes()
    files = json.loads(raw)["files"]
    assert {entry["label"].split(":", 1)[0] for entry in files} == {"Appendix_v1.1.0-shared-copy"}
    assert len(load_approved_hashes(raw)) == len({entry["sha256"] for entry in files})


def test_a_manifested_file_under_an_approved_prefix_is_skipped_and_any_other_is_scanned() -> None:
    sources = {
        "_sources/tpc-di/appendix.sql": COMMENTED_SQL,
        "_sources/tpc-di/edited.sql": COMMENTED_SQL + b" ",
        "other/appendix.sql": COMMENTED_SQL,
    }
    effective = {
        **policy(external=[APPROVED_ENTRY]),
        "external_members": set(),
        "approved_external": frozenset({"_sources/tpc-di/"}),
        "approved_hashes": frozenset({COMMENTED_SQL_SHA}),
    }
    assert [finding.path for finding in scan_sources(ROOT, sources, effective)] == [
        "_sources/tpc-di/edited.sql",
        "other/appendix.sql",
    ]


def write_hashes(tmp_path: Path, hashes: list[str]) -> None:
    (tmp_path / "quality/comment-policy-approved-external-hashes.json").write_text(
        json.dumps({"version": 1, "files": [{"sha256": h, "label": f"f{i}"} for i, h in enumerate(hashes)]}),
        encoding="utf-8",
    )


def base_with_manifest(tmp_path: Path, hashes: list[str]) -> str:
    git_repo(tmp_path, "x = 1\n")
    write_list(tmp_path, APPROVED_LIST["paths"])
    write_hashes(tmp_path, hashes)
    return commit_all(tmp_path)


def test_a_file_whose_hash_is_in_the_base_manifest_passes_the_base_comparison(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = base_with_manifest(tmp_path, [COMMENTED_SQL_SHA])
    add_external_route(tmp_path)
    (tmp_path / "other.sql").write_text(COMMENTED_SQL.decode(), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1
    output = capsys.readouterr().out
    assert "other.sql:1" in output
    assert "_sources/tpc-di" not in output
    (tmp_path / "other.sql").unlink()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 0


def test_the_same_path_with_one_byte_changed_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = base_with_manifest(tmp_path, [COMMENTED_SQL_SHA])
    add_external_route(tmp_path)
    (tmp_path / "_sources/tpc-di/appendix.sql").write_bytes(COMMENTED_SQL + b"\n")
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1
    assert "_sources/tpc-di/appendix.sql:1" in capsys.readouterr().out


@pytest.mark.parametrize("edit", [b"\n", b"-- added\n"])
def test_a_manifested_file_present_at_the_base_is_reported_once_edited(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], edit: bytes
) -> None:
    git_repo(tmp_path, "x = 1\n")
    write_list(tmp_path, APPROVED_LIST["paths"])
    write_hashes(tmp_path, [COMMENTED_SQL_SHA])
    add_external_route(tmp_path)
    base = commit_all(tmp_path)
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", base]
    capsys.readouterr()
    assert main(args) == 0
    (tmp_path / "_sources/tpc-di/appendix.sql").write_bytes(COMMENTED_SQL + edit)
    assert main(args) == 1
    assert "_sources/tpc-di/appendix.sql:1" in capsys.readouterr().out


@pytest.mark.parametrize("staged", [False, True])
def test_a_candidate_cannot_add_a_hash_for_its_own_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], staged: bool
) -> None:
    base = base_with_manifest(tmp_path, [])
    add_external_route(tmp_path)
    write_hashes(tmp_path, [COMMENTED_SQL_SHA])
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base, *(["--staged"] if staged else [])]) == 1
    assert "_sources/tpc-di/appendix.sql:1" in capsys.readouterr().out


def commit_all(tmp_path: Path) -> str:
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "step",
        ],
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], encoding="utf-8").strip()


def write_list(tmp_path: Path, paths: list[str]) -> None:
    (tmp_path / "quality/comment-policy-approved-external.json").write_text(
        json.dumps({"version": 1, "paths": paths}), encoding="utf-8"
    )


def add_external_route(tmp_path: Path) -> None:
    (tmp_path / "_sources/tpc-di").mkdir(parents=True)
    (tmp_path / "_sources/README.md").write_text("sources\n", encoding="utf-8")
    (tmp_path / "_sources/tpc-di/appendix.sql").write_text("-- note\nSELECT 1;\n", encoding="utf-8")
    (tmp_path / "quality/comment-policy.json").write_text(
        json.dumps(policy(external=[APPROVED_ENTRY])), encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)


def test_base_comparison_accepts_an_entry_on_the_base_list_and_scans_its_new_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repo(tmp_path, "x = 1\n")
    write_list(tmp_path, APPROVED_LIST["paths"])
    base = commit_all(tmp_path)
    add_external_route(tmp_path)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1
    captured = capsys.readouterr()
    assert "cannot add or expand" not in captured.err
    assert "_sources/tpc-di/appendix.sql:1" in captured.out


def test_base_comparison_rejects_an_external_entry_when_the_base_has_no_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = git_repo(tmp_path, "x = 1\n")
    add_external_route(tmp_path)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) != 0
    assert "cannot add or expand external exclusions" in capsys.readouterr().err


@pytest.mark.parametrize("staged", [False, True])
def test_a_candidate_cannot_approve_its_own_external_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], staged: bool
) -> None:
    git_repo(tmp_path, "x = 1\n")
    write_list(tmp_path, ["benchbox/_binaries/tpc-di/"])
    base = commit_all(tmp_path)
    write_list(tmp_path, APPROVED_LIST["paths"])
    add_external_route(tmp_path)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base, *(["--staged"] if staged else [])]) != 0
    assert "cannot add or expand external exclusions" in capsys.readouterr().err


def test_ratchet_allows_same_path_wheel_version_bump_without_expanding_exclusions() -> None:
    base_entry = {
        "path": "_project/scripts/vendor/todo_db-0.8.1-py3-none-any.whl",
        "owner": "todo-db",
        "provenance": "_project/scripts/pyproject.toml",
    }
    bumped_entry = {
        "path": "_project/scripts/vendor/todo_db-0.9.1-py3-none-any.whl",
        "owner": "todo-db",
        "provenance": "_project/scripts/pyproject.toml",
    }
    check_ratchet(policy(external=[bumped_entry]), policy(external=[base_entry]))
    with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
        check_ratchet(policy(external=[base_entry, bumped_entry]), policy(external=[base_entry]))
    other_entry = {
        "path": "_project/scripts/vendor/other_pkg-1.0.0-py3-none-any.whl",
        "owner": "todo-db",
        "provenance": "_project/scripts/pyproject.toml",
    }
    with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
        check_ratchet(policy(external=[other_entry]), policy(external=[base_entry]))
    diff_dir_entry = {
        "path": "_project/vendor/todo_db-0.9.1-py3-none-any.whl",
        "owner": "todo-db",
        "provenance": "_project/scripts/pyproject.toml",
    }
    with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
        check_ratchet(policy(external=[diff_dir_entry]), policy(external=[base_entry]))
    diff_prov_entry = {
        "path": "_project/scripts/vendor/todo_db-0.9.1-py3-none-any.whl",
        "owner": "todo-db",
        "provenance": "_project/scripts/other_pyproject.toml",
    }
    with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
        check_ratchet(policy(external=[diff_prov_entry]), policy(external=[base_entry]))


def test_ratchet_rejects_renaming_a_wheel_to_a_different_distribution_and_owner() -> None:
    base_entry = {
        "path": "_project/scripts/vendor/todo_db-0.15.0-py3-none-any.whl",
        "owner": "todo-db",
        "provenance": "_project/scripts/pyproject.toml",
    }
    renamed_entry = {
        "path": "_project/scripts/vendor/tractable-1.4.0-py3-none-any.whl",
        "owner": "tractable",
        "provenance": "_project/scripts/pyproject.toml",
    }
    with pytest.raises(ValueError, match="cannot add or expand external exclusions"):
        check_ratchet(policy(external=[renamed_entry]), policy(external=[base_entry]))


def git_repo(tmp_path: Path, source: str) -> str:
    (tmp_path / "quality").mkdir()
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy()), encoding="utf-8")
    (tmp_path / "a.py").write_text(source, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()


def test_base_comparison_reads_worktree_and_staged_content(tmp_path: Path) -> None:
    base = git_repo(tmp_path, "x = 1\n")
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", base]
    assert main(args) == 0
    (tmp_path / "a.py").write_text("# new\nx = 1\n", encoding="utf-8")
    assert main(args) == 1
    assert main([*args, "--staged"]) == 0
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert main([*args, "--staged"]) == 1


def test_a_digest_payload_error_prints_the_fixture_payload_and_the_policy_doc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = git_repo(tmp_path, "x = 1\n")
    source = "code = input()\nexec(code)\n"
    (tmp_path / "a.py").write_text(source, encoding="utf-8")
    capsys.readouterr()

    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1

    output = capsys.readouterr().out
    payload = next(f.payload for f in python_findings("a.py", source) if f.kind == "payload-error")
    assert payload.startswith("sha256:")
    assert "CP payload-error" in output
    assert payload in output
    assert "docs/internal/comment-policy.md" in output


@pytest.mark.parametrize(
    "finding",
    [
        Finding("a.py", 1, "payload-error", "unterminated comment", "", "select 1 /*"),
        Finding("a.py", 1, "comment", "# note", "", "sha256:" + "0" * 64),
    ],
)
def test_only_a_digest_payload_error_gets_the_fixture_hint(finding: Finding) -> None:
    assert check_comment_policy.fixture_hint(finding) == ""


def launcher_source(files: tuple[str, ...] = ("scripts/comment_syntax.py",)) -> str:
    return f"TRUSTED_FILES = {files!r}\n"


def inherited_violation_repo(tmp_path: Path) -> str:
    git_repo(tmp_path, "x = 1\n")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy()), encoding="utf-8")
    (tmp_path / "b.py").write_text("# inherited\ny = 1\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts/run_comment_policy.py").write_text(launcher_source(), encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "b.py", "quality/comment-policy.json", "scripts/run_comment_policy.py"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "inherited violation",
        ],
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()


def test_staged_scan_covers_only_changed_sources(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = inherited_violation_repo(tmp_path)
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", base]
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    capsys.readouterr()
    assert main([*args, "--staged"]) == 0
    assert "1 source files" in capsys.readouterr().out
    (tmp_path / "a.py").write_text("# added\nx = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    capsys.readouterr()
    assert main([*args, "--staged"]) == 1
    output = capsys.readouterr().out
    assert "a.py:1: CP comment" in output
    assert "b.py" not in output


@pytest.mark.parametrize(
    "target", ["quality/comment-policy.json", "quality/comment-cleanup-scope.json", "scripts/comment_syntax.py"]
)
def test_staged_scan_stays_global_when_policy_or_checker_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    base = inherited_violation_repo(tmp_path)
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", base, "--staged"]
    path = tmp_path / target
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(policy(enforcement="blocking")) if target.endswith(".json") else "x = 1\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", target], check=True)
    capsys.readouterr()
    assert main(args) == 1
    assert "b.py:1: CP comment" in capsys.readouterr().out


def test_candidate_launcher_cannot_drop_a_trusted_file_from_the_trigger_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = inherited_violation_repo(tmp_path)
    (tmp_path / "scripts/run_comment_policy.py").write_text(launcher_source(("scripts/other.py",)), encoding="utf-8")
    (tmp_path / "scripts/comment_syntax.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "scripts/run_comment_policy.py", "scripts/comment_syntax.py"], check=True
    )
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base, "--staged"]) == 1
    assert "b.py:1: CP comment" in capsys.readouterr().out


@pytest.mark.parametrize("launcher", ["def (:\n", "OTHER = 1\n", "TRUSTED_FILES = compute()\n"])
def test_unreadable_base_launcher_fails_closed_to_a_global_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], launcher: str
) -> None:
    inherited_violation_repo(tmp_path)
    (tmp_path / "scripts/run_comment_policy.py").write_text(launcher, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "scripts/run_comment_policy.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "bad launcher",
        ],
        check=True,
    )
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base, "--staged"]) == 1
    assert "b.py:1: CP comment" in capsys.readouterr().out


def test_launcher_trusted_files_come_from_the_base_launcher_constant() -> None:
    base = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    assert check_comment_policy.launcher_trusted_files(ROOT, base) == set(TRUSTED_FILES)


def test_staged_consumer_validation_rejects_missing_consumer(tmp_path: Path) -> None:
    git_repo(tmp_path, "x = 1\n")
    with pytest.raises(ValueError, match="exception consumer missing: gone.py"):
        check_comment_policy.validate_consumers(
            tmp_path, policy(exceptions=[{**exception(), "consumer": "gone.py"}]), staged=True
        )


def test_expired_policy_fails_owner_transition_but_not_inherited_advisory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repo(tmp_path, "# noqa: F401\n")
    advisory_policy = policy(enforcement="advisory")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(advisory_policy), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "advisory",
        ],
        check=True,
    )
    advisory_base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    expired = policy(enforcement="advisory", exceptions=[exception(consumer="a.py", expires="2000-01-01")])
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(expired), encoding="utf-8")
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", advisory_base]
    assert main(args) == 1
    assert "quality/comment-policy.json:1: CP policy-error" in capsys.readouterr().out
    assert main(["--root", str(tmp_path), "--mode", "report", "--base", advisory_base]) == 0
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "expired",
        ],
        check=True,
    )
    inherited_base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "a.py").write_text("# noqa: F401\nx = 1\n", encoding="utf-8")
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", inherited_base]) == 0
    assert "configuration or parser failure" not in capsys.readouterr().err


def test_enforcement_value_is_validated_and_defaults_to_blocking() -> None:
    assert load_policy(json.dumps(policy()).encode()).get("enforcement", "blocking") == "blocking"
    assert load_policy(json.dumps(policy(enforcement="advisory")).encode())["enforcement"] == "advisory"
    with pytest.raises(ValueError, match="advisory or blocking"):
        load_policy(json.dumps(policy(enforcement="warn")).encode())
    assert load_policy((ROOT / "quality/comment-policy.json").read_bytes())["enforcement"] in {"advisory", "blocking"}
    for malformed in ([], {}, 1, None):
        with pytest.raises(ValueError, match="advisory or blocking"):
            load_policy(json.dumps(policy(enforcement=malformed)).encode())


def test_enforcement_can_be_tightened_but_never_relaxed() -> None:
    check_ratchet(policy(enforcement="blocking"), policy(enforcement="advisory"))
    check_ratchet(policy(enforcement="advisory"), policy(enforcement="advisory"))
    check_ratchet(policy(enforcement="blocking"), policy())
    with pytest.raises(ValueError, match="relaxed"):
        check_ratchet(policy(enforcement="advisory"), policy(enforcement="blocking"))
    with pytest.raises(ValueError, match="relaxed"):
        check_ratchet(policy(enforcement="advisory"), policy())


def test_advisory_enforcement_reports_findings_without_failing_the_comparison(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = git_repo(tmp_path, "x = 1\n")
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", base]
    (tmp_path / "a.py").write_text("# new\nx = 1\n", encoding="utf-8")
    assert main(args) == 1
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(enforcement="advisory")), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "advisory",
        ],
        check=True,
    )
    advisory_base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    capsys.readouterr()
    advisory = ["--root", str(tmp_path), "--mode", "strict", "--base", advisory_base]
    assert main(advisory) == 0
    out = capsys.readouterr().out
    assert "a.py:1: CP comment" in out
    assert "enforcement is advisory" in out
    subprocess.run(["git", "-C", str(tmp_path), "update-ref", "refs/remotes/origin/develop", "HEAD"], check=True)
    assert main(["--root", str(tmp_path), "--mode", "strict"]) == 1
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", "f" * 40]) == 2


def test_advisory_annotations_escape_path_and_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *args, **_: printed.append(" ".join(map(str, args))))
    finding = Finding("dir,x::y%z.py", 7, "comment", "# 100%\r::set-output name=a::b")
    assert check_comment_policy.exit_status("strict", policy(enforcement="advisory"), [finding], compared=True) == 0
    annotation = next(line for line in printed if line.startswith("::warning"))
    assert annotation.startswith("::warning file=dir%2Cx%3A%3Ay%25z.py,line=7::")
    assert "\r" not in annotation and "set-output" not in annotation


def commit_policy(tmp_path: Path, enforcement: str) -> str:
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(enforcement=enforcement)), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            enforcement,
            "--allow-empty",
        ],
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()


def test_advisory_reports_unanalyzable_input_but_still_returns_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repo(tmp_path, "x = 1\n")
    base = commit_policy(tmp_path, "advisory")
    (tmp_path / "a.py").write_text("def broken(\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 0
    out = capsys.readouterr().out
    assert "CP coverage-error" in out
    assert "(1 are inputs the checker could not analyze)" in out


def test_flipping_to_blocking_does_not_block_itself_but_the_next_change_is(tmp_path: Path) -> None:
    git_repo(tmp_path, "x = 1\n")
    advisory_base = commit_policy(tmp_path, "advisory")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(enforcement="blocking")), encoding="utf-8")
    (tmp_path / "a.py").write_text("# new\nx = 1\n", encoding="utf-8")
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", advisory_base]) == 0
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "flip",
        ],
        check=True,
    )
    blocking_base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "a.py").write_text("# new\n# another\nx = 1\n", encoding="utf-8")
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", blocking_base]) == 1
    assert main(["--root", str(tmp_path), "--mode", "report"]) == 0


def test_hostile_paths_cannot_start_a_workflow_command_in_the_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    git_repo(tmp_path, "x = 1\n")
    base = commit_policy(tmp_path, "advisory")
    hostile = "::add-mask::secret.py"
    (tmp_path / hostile).write_text("# new\n", encoding="utf-8")
    (tmp_path / "##[stop-commands]hidden.py").write_text("# ##[add-mask]comment-policy\n", encoding="utf-8")
    newline_name = "one.py\n::stop-commands::token\ntwo.py"
    try:
        (tmp_path / newline_name).write_text("# new\n", encoding="utf-8")
    except OSError:
        newline_name = ""
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 0
    output = capsys.readouterr().out
    lines = output.splitlines()
    assert "##[" not in output
    assert not [line for line in lines if line.lstrip().startswith("::") and not line.startswith("::warning ")]
    assert not any(line.lstrip().startswith(("::add-mask", "::stop-commands")) for line in lines)
    if newline_name:
        assert not any(line.strip() == "::stop-commands::token" for line in lines)


def test_legacy_command_markers_are_neutralized_in_text_and_annotations() -> None:
    for value in ("# ##[add-mask]comment-policy", "scripts/##[stop-commands]hidden.py"):
        assert "##[" not in check_comment_policy.plain_text(value)
        assert "##[" not in policy_runner.plain_text(value)
        assert "##[" not in check_comment_policy.annotation_text(value)
        assert "##[" not in check_comment_policy.annotation_text(value, property_value=True)
    assert policy_runner.plain_text("::stop-commands::x").startswith("\\::")
    assert policy_runner.plain_text("line one\n::add-mask::x") == "line one\\x0a::add-mask::x"


def test_comment_policy_job_sets_up_every_tool_before_the_candidate_checkout() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["short-checks"]["steps"]
    policy = next(index for index, step in enumerate(steps) if step.get("id") == "comment-policy")
    uses = [str(step.get("uses", "")).split("@")[0] for step in steps[:policy]]
    assert all(uses), "no command may run before the comment-policy step"
    checkout = uses.index("actions/checkout")
    for tool in ("actions/setup-python", "astral-sh/setup-uv"):
        assert uses.index(tool) < checkout, f"{tool} must run before the candidate checkout"
    assert uses[checkout + 1 : policy] == ["./.github/actions/tested-base"]
    assert steps[policy]["name"].startswith("Enforce")
    (resolve,) = yaml.safe_load((ROOT / ".github/actions/tested-base/action.yml").read_text(encoding="utf-8"))["runs"][
        "steps"
    ]
    assert not re.search(r"python|uv |make |node |sh |scripts/|_project/|\./", resolve["run"])


def test_comment_policy_job_does_not_let_setup_uv_scan_the_candidate_checkout() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["short-checks"]["steps"]
    uv = next(step for step in steps if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"))
    assert uv["with"] == {
        "enable-cache": False,
        "working-directory": "${{ runner.temp }}",
        "ignore-empty-workdir": True,
    }


def test_candidate_cannot_relax_blocking_enforcement_in_a_comparison(tmp_path: Path) -> None:
    (tmp_path / "quality").mkdir()
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(enforcement="blocking")), encoding="utf-8")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "quality/comment-policy.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "blocking",
        ],
        check=True,
    )
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(enforcement="advisory")), encoding="utf-8")
    (tmp_path / "a.py").write_text("# new\nx = 1\n", encoding="utf-8")
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 2


def test_new_exception_cannot_self_authorize_source(tmp_path: Path) -> None:
    base = git_repo(tmp_path, "x = 1\n")
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "quality/comment-policy.json").write_text(
        json.dumps(policy(exceptions=[exception()])), encoding="utf-8"
    )
    (tmp_path / "a.py").write_text("x = 1 # noqa: F401\n", encoding="utf-8")
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1


def test_missing_base_and_unpinned_bootstrap_fail(tmp_path: Path) -> None:
    base = git_repo(tmp_path, "x = 1\n")
    assert main(["--root", str(tmp_path), "--mode", "strict"]) == 2
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", "f" * 40]) == 2
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base, "--bootstrap"]) == 2


def test_bootstrap_base_is_refused_when_a_policy_registry_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = plain_repo(tmp_path, "x = 1\n")
    (tmp_path / "quality").mkdir()
    (tmp_path / "quality/comment-policy.json").write_text("{}", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json"], check=True)
    with_registry = commit_change(tmp_path, "x = 2\n")
    monkeypatch.setattr("check_comment_policy.BOOTSTRAP_BASE", pin)
    monkeypatch.setattr("run_comment_policy.BOOTSTRAP_BASE", pin)
    assert not check_comment_policy.bootstrap_base_allowed(tmp_path, with_registry)
    assert not policy_runner.bootstrap_base_allowed(tmp_path, with_registry)


def git_run(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def merge_commit_repo(tmp_path: Path) -> tuple[str, str, str]:
    event_base = plain_repo(tmp_path, "x = 1\n")
    git_run(tmp_path, "checkout", "-q", "-b", "pr")
    (tmp_path / "pr.py").write_text("y = 1\n", encoding="utf-8")
    git_run(tmp_path, "add", "pr.py")
    git_run(tmp_path, "commit", "-qm", "pr")
    pr_head = git_run(tmp_path, "rev-parse", "HEAD")
    git_run(tmp_path, "checkout", "-q", "-B", "target", event_base)
    (tmp_path / "target.py").write_text("z = 1\n", encoding="utf-8")
    git_run(tmp_path, "add", "target.py")
    git_run(tmp_path, "commit", "-qm", "target moved on")
    target_tip = git_run(tmp_path, "rev-parse", "HEAD")
    git_run(tmp_path, "checkout", "-q", "--detach", target_tip)
    git_run(tmp_path, "merge", "--no-ff", "-qm", "merge ref", pr_head)
    return event_base, target_tip, pr_head


def test_ci_comparison_base_is_the_merge_target_not_the_stale_event_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event_base, target_tip, pr_head = merge_commit_repo(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    assert policy_runner.comparison_base(tmp_path, event_base) == event_base
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert policy_runner.comparison_base(tmp_path, event_base) == target_tip
    with pytest.raises(ValueError, match="not an ancestor"):
        policy_runner.comparison_base(tmp_path, pr_head)
    git_run(tmp_path, "checkout", "-q", "--detach", target_tip)
    assert policy_runner.comparison_base(tmp_path, event_base) == event_base


def test_local_runs_keep_the_requested_base_even_on_a_merge_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event_base, _target_tip, _pr_head = merge_commit_repo(tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert policy_runner.comparison_base(tmp_path, event_base) == event_base


def test_checker_command_compares_against_the_given_base(tmp_path: Path) -> None:
    command = policy_runner.checker_command(Path("python"), tmp_path, tmp_path, "c" * 40, bootstrap=True, staged=False)
    assert command[command.index("--base") + 1] == "c" * 40
    assert "--bootstrap" in command
    assert "--staged" not in command


def test_launcher_runs_the_base_copy_of_the_checker_in_strict_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_repo(tmp_path, "x = 1\n")
    recorded = tmp_path / "argv.json"
    entry = tmp_path / "scripts/comment_policy_entry.py"
    entry.parent.mkdir()
    entry.write_text(
        f"import json, sys\nopen({str(recorded)!r}, 'w').write(json.dumps(sys.argv[1:]))\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "scripts/comment_policy_entry.py"], check=True)
    base = commit_change(tmp_path, "x = 2\n")
    entry.write_text("raise SystemExit(7)\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "scripts/comment_policy_entry.py"], check=True)
    commit_change(tmp_path, "x = 3\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(policy_runner, "TRUSTED_FILES", ("scripts/comment_policy_entry.py",))
    monkeypatch.setattr(policy_runner, "parser_environment", lambda _trusted: (Path(sys.executable), dict(os.environ)))
    assert policy_runner.main(["--base", base]) == 0
    argv = json.loads(recorded.read_text(encoding="utf-8"))
    assert argv[argv.index("--mode") + 1] == "strict"
    assert argv[argv.index("--base") + 1] == base


def test_launcher_full_scan_compares_against_the_checked_out_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_repo(tmp_path, "x = 1\n")
    recorded = tmp_path / "argv.json"
    entry = tmp_path / "scripts/comment_policy_entry.py"
    entry.parent.mkdir()
    entry.write_text(
        f"import json, sys\nopen({str(recorded)!r}, 'w').write(json.dumps(sys.argv[1:]))\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "scripts/comment_policy_entry.py"], check=True)
    head = commit_change(tmp_path, "x = 2\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("BASE_REF", raising=False)
    monkeypatch.setattr(policy_runner, "TRUSTED_FILES", ("scripts/comment_policy_entry.py",))
    monkeypatch.setattr(policy_runner, "parser_environment", lambda _trusted: (Path(sys.executable), dict(os.environ)))
    assert policy_runner.main(["--full"]) == 0
    argv = json.loads(recorded.read_text(encoding="utf-8"))
    assert "--full" in argv
    assert argv[argv.index("--base") + 1] == head
    assert policy_runner.main(["--full", "--base", head]) == 2


def test_launcher_without_full_does_not_ask_for_a_full_scan() -> None:
    command = policy_runner.checker_command(
        Path("python"), Path("t"), Path("r"), "c" * 40, bootstrap=False, staged=False
    )
    assert "--full" not in command
    assert "--full" in policy_runner.checker_command(
        Path("python"), Path("t"), Path("r"), "c" * 40, bootstrap=False, staged=False, full=True
    )


def test_local_default_base_is_the_branch_point_when_develop_moved_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    branch_point = git_repo(tmp_path, "x = 1\n")
    subprocess.run(["git", "-C", str(tmp_path), "branch", "-q", "develop-tip"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "develop-tip"], check=True)
    develop_tip = commit_change(tmp_path, "x = 2\n")
    subprocess.run(["git", "-C", str(tmp_path), "update-ref", "refs/remotes/origin/develop", develop_tip], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "-B", "feature", branch_point], check=True)
    feature_head = commit_change(tmp_path, "x = 3\n")
    assert resolve_base(tmp_path, None) == branch_point
    assert resolve_base(tmp_path, feature_head) == feature_head
    with pytest.raises(ValueError, match="is not in this branch's history"):
        resolve_base(tmp_path, develop_tip)


def commit_change(tmp_path: Path, source: str) -> str:
    (tmp_path / "a.py").write_text(source, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "next",
        ],
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()


def plain_repo(tmp_path: Path, source: str) -> str:
    (tmp_path / "a.py").write_text(source, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return commit_change(tmp_path, source)


def test_bootstrap_base_allows_only_descendants_of_the_initial_rollout_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = plain_repo(tmp_path, "x = 1\n")
    descendant = commit_change(tmp_path, "x = 2\n")
    monkeypatch.setattr("check_comment_policy.BOOTSTRAP_BASE", pin)
    monkeypatch.setattr("run_comment_policy.BOOTSTRAP_BASE", pin)
    assert check_comment_policy.bootstrap_base_allowed(tmp_path, pin)
    assert check_comment_policy.bootstrap_base_allowed(tmp_path, descendant)
    assert policy_runner.bootstrap_base_allowed(tmp_path, descendant)
    assert not check_comment_policy.bootstrap_base_allowed(tmp_path, "f" * 40)
    assert not policy_runner.bootstrap_base_allowed(tmp_path, "f" * 40)
    monkeypatch.setattr("check_comment_policy.BOOTSTRAP_BASE", descendant)
    assert not check_comment_policy.bootstrap_base_allowed(tmp_path, pin)


def test_bootstrap_base_is_refused_once_the_trusted_launcher_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = plain_repo(tmp_path, "x = 1\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run_comment_policy.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "scripts/run_comment_policy.py"], check=True)
    with_launcher = commit_change(tmp_path, "x = 2\n")
    monkeypatch.setattr("check_comment_policy.BOOTSTRAP_BASE", pin)
    monkeypatch.setattr("run_comment_policy.BOOTSTRAP_BASE", pin)
    assert check_comment_policy.bootstrap_base_allowed(tmp_path, pin)
    assert not check_comment_policy.bootstrap_base_allowed(tmp_path, with_launcher)
    assert not policy_runner.bootstrap_base_allowed(tmp_path, with_launcher)


@pytest.mark.parametrize(
    "event_name,event",
    [
        ("pull_request", {"pull_request": {"base": {"sha": "a" * 40}}}),
        ("merge_group", {"merge_group": {"base_sha": "a" * 40}}),
    ],
)
def test_ci_event_rejects_base_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_name: str, event: dict
) -> None:
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_file))
    with pytest.raises(ValueError, match="platform event"):
        resolve_base(tmp_path, "b" * 40)


@pytest.mark.parametrize(
    "source,expected",
    [
        ("SELECT ARRAY[1 /* explanation */];", ["/* explanation */"]),
        ("SELECT payload #>> '{a}' FROM t;", []),
        ("SELECT * FROM #temporary_table;", []),
    ],
)
def test_sql_array_and_operator_contexts(source: str, expected: list[str]) -> None:
    assert [text for _, text in sql_comments(source)] == expected


@pytest.mark.parametrize("source", ['sql = "VALUES (1) -- explanation"', 'sql = f"SELECT {column} -- explanation"'])
def test_sql_literals_and_fstrings_in_python(source: str) -> None:
    assert [f.text for f in python_findings("a.py", source)] == ["-- explanation"]


@pytest.mark.parametrize(
    "path",
    [".gitignore", ".gitattributes", ".dockerignore", ".importlinter", "skill-sync.conf", "scripts/a.zsh", "scripts/a"],
)
def test_extensionless_and_config_source_are_included(path: str) -> None:
    assert scan_sources(ROOT, {path: b"# explanation\n"}, policy())


def test_executable_python_heredoc() -> None:
    source = "python3 - <<'PY'\n# explanation\nPY\n"
    findings = scan("ci.sh", source, "bash")
    assert [(f.kind, f.text) for f in findings] == [("comment", "# explanation")]


def test_jsonc_and_json_script_are_data() -> None:
    assert not scan_sources(ROOT, {"a.jsonc": b'{"enabled":true}'}, policy())
    assert not scan_sources(ROOT, {"a.html": b'<script type="application/json">{"enabled":true}</script>'}, policy())


def test_removing_exception_revokes_permission(tmp_path: Path) -> None:
    base = git_repo(tmp_path, "x = 1 # noqa: F401\n")
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    registry = tmp_path / "quality/comment-policy.json"
    registry.write_text(json.dumps(policy(exceptions=[exception()])), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json", "pyproject.toml"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture permission",
        ],
        check=True,
    )
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    registry.write_text(json.dumps(policy()), encoding="utf-8")
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1


@pytest.mark.parametrize("source", ['__doc__: str = "prose"', '__doc__ += "prose"', 'f"inert {value}"'])
def test_other_python_prose_forms(source: str) -> None:
    assert python_findings("a.py", source)


def test_python_sql_context_avoids_docstrings_and_fstring_fragments() -> None:
    assert [f.kind for f in python_findings("a.py", '"Show plan evolution -- details"')] == ["docstring"]
    assert not python_findings("a.py", "sql = f\"SELECT * FROM t WHERE x = '{value}'\"")
    assert [f.text for f in python_findings("a.py", 'conn.execute("PRAGMA foreign_keys=ON; -- explanation")')] == [
        "-- explanation"
    ]


@pytest.mark.parametrize("keyword", ["query", "sql", "statement_sql"])
def test_python_sql_context_routes_designated_keyword_arguments(keyword: str) -> None:
    source = f'conn.execute({keyword}="SELECT 1 -- explanation")\n'
    assert [f.text for f in python_findings("a.py", source)] == ["-- explanation"]


def test_python_sql_context_rejects_unrelated_keyword_arguments() -> None:
    assert not python_findings("a.py", 'conn.execute(timeout="SELECT 1 -- explanation")\n')
    assert not python_findings("a.py", 'logger.info(message="not SQL -- explanation")\n')


@pytest.mark.parametrize(
    "source", ["SELECT [1 /* explanation */, 2];", "SELECT 1 FROM t WHERE x = 1 AND [--flag] = 1;"]
)
def test_ambiguous_sql_brackets_require_dialect(source: str) -> None:
    assert scan("a.sql", source, "sql")[0].kind == "coverage-error"
    assert [text for _, text in sql_comments(source, "duckdb")] or not sql_comments(source, "tsql")


@pytest.mark.parametrize(
    "path",
    [
        "results-explorer/a.mts",
        "docker/a.java",
        "benchbox/a.properties",
        ".github/CODEOWNERS",
        "scripts/a.zsh",
        "scripts/new-format.xyz",
    ],
)
def test_closed_inventory_discovers_maintained_sources(tmp_path: Path, path: str) -> None:
    git_repo(tmp_path, "x=1")
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# explanation", encoding="utf-8")
    assert path in source_paths(tmp_path, False)
    subprocess.run(["git", "-C", str(tmp_path), "add", path], check=True)
    assert path in source_paths(tmp_path, True)


def test_zsh_shebang_is_minimum_directive() -> None:
    assert [f.kind for f in scan("a.zsh", "#!/bin/zsh\n# explanation\n", "bash")] == ["comment", "comment"]


@pytest.mark.parametrize(
    "source", ["printf python <<'EOF'\necho ok\nEOF\n", "python script.py <<'EOF'\n# input data\nEOF\n"]
)
def test_heredoc_arguments_and_script_input_are_data(source: str) -> None:
    assert not scan("a.sh", source, "bash")


@pytest.mark.parametrize(
    "header",
    ["uv run --project . python -", "uv run --with pkg python -", "env -u FOO python -"],
)
def test_heredoc_wrapper_option_operands_reach_stdin_consumer(header: str) -> None:
    assert [f.text for f in scan("a.sh", f"{header} <<'PY'\n# explanation\nPY\n", "bash")] == ["# explanation"]


@pytest.mark.parametrize(
    "header",
    [
        "FOO=bar python -",
        "env FOO=bar python -",
        'env -S "python -"',
        'env --split-string="python -"',
    ],
)
def test_heredoc_env_assignments_and_static_split_string_reach_stdin_consumer(header: str) -> None:
    assert [f.text for f in scan("a.sh", f"{header} <<'PY'\n# explanation\nPY\n", "bash")] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        "env -S \"$COMMAND\" <<'PY'\n# explanation\nPY\n",
        "env -S \"python script.py -\" <<'PY'\n# input data\nPY\n",
    ],
)
def test_heredoc_dynamic_or_wrong_stdin_interpreter_fails_closed(source: str) -> None:
    findings = scan("a.sh", source, "bash")
    if "script.py" in source:
        assert not findings
    else:
        assert findings[0].kind == "coverage-error"


def test_env_split_string_malformed_operand_fails_closed() -> None:
    with pytest.raises(ValueError, match="malformed env split-string operand"):
        stdin_language(["env", "-S", "'python -"])


@pytest.mark.parametrize("operand", ["python - # ignored", r"python - \\c", "python - ${COMMAND}"])
def test_env_split_string_special_gnu_syntax_fails_closed(operand: str) -> None:
    with pytest.raises(ValueError, match="unsupported env split-string syntax"):
        stdin_language(["env", "-S", operand])


@pytest.mark.parametrize("operand", ["python - # ignored", r"python - \\c", "python - ${COMMAND}"])
def test_env_split_string_special_syntax_is_reported_by_source_scan(operand: str) -> None:
    findings = scan("a.sh", f"env -S '{operand}' <<'PY'\n# explanation\nPY\n", "bash")
    assert findings[0].kind == "coverage-error"


def test_heredoc_module_wrapper_requires_explicit_consumer_support() -> None:
    findings = scan("a.sh", "uv run --module python - <<'PY'\n# explanation\nPY\n", "bash")
    assert findings[0].kind == "coverage-error"


def test_heredoc_unknown_wrapper_option_fails_closed() -> None:
    findings = scan("a.sh", "uv run --unknown value python - <<'PY'\n# explanation\nPY\n", "bash")
    assert findings[0].kind == "coverage-error"


@pytest.mark.parametrize("command", ["python -", "uv run python -"])
def test_conditional_heredoc_retains_executable_payload(command: str) -> None:
    source = f"if {command} <<'PY'\n# explanation\npass\nPY\nthen\n  echo ok\nfi\n"
    findings = scan("a.sh", source, "bash")
    assert [(finding.line, finding.text) for finding in findings] == [(2, "# explanation")]


def test_conditional_heredoc_unknown_consumer_fails_visibly() -> None:
    source = "if \"$tool\" - <<'PY'\n# explanation\nPY\nthen\n  echo ok\nfi\n"
    assert [finding.kind for finding in scan("a.sh", source, "bash")] == ["coverage-error"]


def test_multiple_heredocs_and_continued_header() -> None:
    source = "python - \\\n <<'A' <<'B'\n# unused input\nA\n# explanation\nB\n"
    assert [f.text for f in scan("a.sh", source, "bash")] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        "write_sql: 'SELECT 1 -- explanation'",
        "cleanup_sql: 'DELETE FROM t -- explanation'",
        "platform_overrides:\n  duckdb: 'SELECT 1 -- explanation'",
    ],
)
def test_repository_sql_carriers_are_routed(source: str) -> None:
    assert [f.text for f in scan("a.yaml", source, "yaml")] == ["-- explanation"]


def test_myst_metadata_and_nested_examples() -> None:
    source = "```{tags}\npython\n```\n```{toctree}\nindex\n```\n````{note}\n```python\n# explanation\n```\n````\n"
    assert [(f.line, f.text) for f in scan("docs/a.md", source, "examples")] == [(9, "# explanation")]
    source = "  ```python\n  # explanation\n  ```\n"
    assert [(f.line, f.text) for f in scan("docs/a.md", source, "examples")] == [(2, "# explanation")]


def test_rst_nested_code_is_dedented() -> None:
    source = "   .. code-block:: python\n      :linenos:\n\n      # explanation\n      x=1\n"
    assert [(f.line, f.text) for f in scan("docs/a.rst", source, "examples")] == [(4, "# explanation")]


def test_exception_budget_counts_each_copy() -> None:
    registered = load_policy(json.dumps(policy(exceptions=[exception()])).encode())
    assert len(scan_sources(ROOT, {"a.py": b"x=1 # noqa: F401\ny=2 # noqa: F401\n"}, registered)) == 1


@pytest.mark.parametrize("completed", [[], ["a.py", "vendor/"]])
def test_policy_rejects_the_retired_completed_key(completed: list[str]) -> None:
    with pytest.raises(ValueError, match="schema"):
        load_policy(json.dumps({**policy(), "completed": completed}).encode())


def test_fixture_exception_binds_payload_kind_text_and_count() -> None:
    entry = exception("-- explanation", kind="fixture", payload="SELECT 1 -- explanation", finding_kind="comment")
    registered = load_policy(json.dumps(policy(exceptions=[entry])).encode())
    finding = Finding("a.py", 1, "comment", "-- explanation", payload="SELECT 1 -- explanation")
    assert allowed(finding, registered, "")
    assert not allowed(
        Finding("a.py", 1, "comment", "-- explanation", payload="SELECT 2 -- explanation"), registered, ""
    )


def test_report_handles_provenance_excluded_vendor_binary(tmp_path: Path) -> None:
    git_repo(tmp_path, "# legacy\n")
    path = "_project/scripts/vendor/package.whl"
    binary = tmp_path / path
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"PK\x03\x04\xff")
    (tmp_path / "quality/comment-policy.json").write_text(
        json.dumps(policy(external=[{"path": path, "owner": "upstream", "provenance": "a.py"}])), encoding="utf-8"
    )
    assert path in source_paths(tmp_path, False)
    assert main(["--root", str(tmp_path), "--mode", "report"]) == 0


def test_parser_environment_installs_only_trusted_material(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []
    monkeypatch.setenv("PYTHONPATH", "candidate")
    monkeypatch.setenv("UV_INDEX_URL", "https://candidate.invalid/simple")

    def install(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        commands.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("run_comment_policy.subprocess.run", install)
    python, env = parser_environment(tmp_path)
    assert str(python).startswith(str(tmp_path))
    assert "PYTHONPATH" not in env and "UV_INDEX_URL" not in env
    assert "--require-hashes" in commands[1][0]
    assert str(tmp_path / "comment-policy-requirements.txt") in commands[1][0]
    assert len(commands) == 2


def test_comment_policy_trust_roots_require_soundness_review() -> None:
    routes = (ROOT / ".github/soundness-paths.txt").read_text().splitlines()
    for path in (*TRUSTED_FILES, "scripts/run_comment_policy.py", "quality/comment-policy.json"):
        assert "file\t" + path in routes


def test_new_files_do_not_inherit_vendor_directory_exclusion() -> None:
    registered = policy(external=[{"path": "vendor/", "owner": "upstream", "provenance": "README.md"}])
    registered["external_members"] = {"vendor/old.py"}
    findings = scan_sources(ROOT, {"vendor/old.py": b"# upstream\n", "vendor/new.py": b"# explanation\n"}, registered)
    assert [(f.path, f.text) for f in findings] == [("vendor/new.py", "# explanation")]


def test_invalid_source_encoding_is_inventory_debt_in_report(tmp_path: Path) -> None:
    git_repo(tmp_path, "x=1")
    (tmp_path / "a.py").write_bytes(b"\xff")
    assert main(["--root", str(tmp_path), "--mode", "report"]) == 0
    subprocess.run(["git", "-C", str(tmp_path), "update-ref", "refs/remotes/origin/develop", "HEAD"], check=True)
    assert main(["--root", str(tmp_path), "--mode", "strict"]) == 1


@pytest.mark.parametrize(
    "source",
    [
        'exec("# explanation")',
        'eval("1 # explanation")',
        'compile("# explanation", "generated", "exec")',
        'code = "# explanation"\nexec(code)',
        'code = "# " + "explanation"\nexec(code)',
        'import builtins as bi\nbi.exec("# explanation")',
        'from builtins import exec as run\nrun("# explanation")',
        'exec(compile("# explanation", "generated", "exec"))',
        'import subprocess\nsubprocess.run(["python3", "-c", "# explanation"])',
        'import subprocess, sys\nsubprocess.run([sys.executable, "-c", "# explanation"])',
        "import subprocess\nsubprocess.run(\"python3 -c '# explanation'\", shell=True)",
        'import subprocess\nsubprocess.run(args=["python3", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(args="echo ok # explanation", shell=True)',
    ],
)
def test_python_executable_strings_reach_scanner(source: str) -> None:
    assert [f.text for f in python_findings("a.py", source)] == ["# explanation"]


@pytest.mark.parametrize(
    ("source", "text"),
    [
        ('import subprocess\nsubprocess.run(["ssh", "host", "python3 -c \'# explanation\'"])', "# explanation"),
        (
            'import subprocess\nsubprocess.run(["watch", "-n", "1", "bash -c \'echo ok # explanation\'"])',
            "# explanation",
        ),
        ('import subprocess\nsubprocess.run(["ssh", "host", "echo ok # bare"])', "# bare"),
        (
            'import subprocess\nsubprocess.run(["xargs", "-I{}", "sh -c \'echo ok # explanation\'"])',
            "# explanation",
        ),
        ('import subprocess\nsubprocess.run(["ssh", "host", "python3", "-c", "# split"])', "# split"),
        (
            'import subprocess\nsubprocess.run(["docker", "exec", "container", "/opt/My Tools/python3", "-c", "# hidden"])',
            "# hidden",
        ),
        (
            'import subprocess\nsubprocess.run(["ssh", "host", "true # hidden\\n/usr/bin/python3"])',
            "# hidden",
        ),
    ],
)
def test_python_runner_command_strings_are_scanned(source: str, text: str) -> None:
    assert [f.text for f in python_findings("a.py", source)] == [text]


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run(["ssh", "host", "ls -l"])',
        'import subprocess\nsubprocess.run(["ssh", host, command])',
        'import subprocess\nsubprocess.run(["xargs", "-I{}", "echo", "hi"])',
    ],
)
def test_python_runner_commands_without_static_strings_stay_clean(source: str) -> None:
    assert python_findings("a.py", source) == []


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess, sys\nsubprocess.run([sys.executable, "-m", "pytest", "-c", config])',
        'import subprocess\nsubprocess.run(["python3", "probe.py", "-c", config])',
        'import subprocess\nsubprocess.run(["python3", "--", "probe.py", "-c", config])',
        'import subprocess\nsubprocess.run(["pytest", "-c", config])',
    ],
)
def test_application_options_are_not_executable_source(source: str) -> None:
    assert not python_findings("a.py", source)


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", "echo ok # explanation"])',
        'import subprocess\nsubprocess.run(["bash", "-e", "-c", "echo ok # explanation"])',
        'import subprocess\nsubprocess.run(["bash", "+o", "pipefail", "-c", "echo ok # explanation"])',
        'import subprocess\nsubprocess.run(["python3", "-W", "ignore", "-X", "dev", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(["python3", "-I", "-B", "-c", "# explanation"])',
    ],
)
def test_interpreter_options_preserve_inline_source_scanning(source: str) -> None:
    assert [finding.text for finding in python_findings("a.py", source)] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run([program, "-c", source])',
        'import subprocess\nsubprocess.run(["python3", option, "-c", source])',
        'import subprocess\nsubprocess.run(["python3", "--unknown", "-c", source])',
        'import subprocess\nsubprocess.run(["python3", "-W", option, "-c", source])',
    ],
)
def test_unknown_inline_process_source_still_fails_visibly(source: str) -> None:
    findings = python_findings("a.py", source)
    assert [finding.kind for finding in findings] == ["payload-error"]


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run(["/bin/bash", "-e", "-c", "echo ok # explanation"])',
        'import subprocess\nsubprocess.run(["/usr/bin/env", "-u", "IGNORED", "TOKEN=value", "python3", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(["env", "-S", "python3 -c", "# explanation"])',
        'import subprocess\nsubprocess.run(["/usr/bin/uv", "run", "--with", "pkg", "--", "/usr/bin/python3", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(["env", "uv", "run", "--", "python3", "-c", "# explanation"])',
    ],
)
def test_wrapped_and_absolute_inline_interpreters_are_scanned(source: str) -> None:
    assert [finding.text for finding in python_findings("a.py", source)] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run(["uv", "tree", "python3", "-c", "# input data"])',
        'import subprocess\nsubprocess.run(["uv", "run", "pytest", "-c", "pytest.ini"])',
    ],
)
def test_non_interpreter_wrapper_commands_are_not_inline_source(source: str) -> None:
    assert not python_findings("a.py", source)


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run(["env", "--unknown", "python3", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(["uv", "run", "--unknown", "python3", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(["env", option, "python3", "-c", "# explanation"])',
        'import subprocess\nsubprocess.run(["uv", "run", "python3", "-c", source])',
        'import subprocess\nsubprocess.run(["env", "-S", "python3 -c $CODE"])',
        'import subprocess\nsubprocess.run(["uv", "run", "--module", "python3", "-c", "# input data"])',
        'import subprocess\nsubprocess.run(["env", "uv", "run", "--module", "python3", "-c", "# input data"])',
    ],
)
def test_unknown_wrapper_execution_fails_visibly(source: str) -> None:
    assert [finding.kind for finding in python_findings("a.py", source)] == ["payload-error"]


def test_absolute_node_inline_source_reports_existing_adapter_gap() -> None:
    source = 'import subprocess\nsubprocess.run(["/usr/bin/node", "-e", "// explanation"])'
    findings = python_findings("a.py", source)
    assert [(finding.kind, finding.payload) for finding in findings] == [("coverage-error", "// explanation")]


@pytest.mark.parametrize(
    "source", ["exec(source)", 'code = code + "text"\nexec(code)', 'code = "before"\ncode = "after"\nexec(code)']
)
def test_python_unresolved_execution_fails_visibly(source: str) -> None:
    assert python_findings("a.py", source)[0].kind == "payload-error"


@pytest.mark.parametrize(
    "source",
    [
        'def exec(value):\n    return value\nexec("# data")',
        'def f(exec):\n    return exec("# data")',
        'text = "# data"',
    ],
)
def test_local_execution_names_and_ordinary_strings_are_data(source: str) -> None:
    assert not python_findings("a.py", source)


@pytest.mark.parametrize(
    "source",
    [
        'python3 -c "# explanation"',
        "eval 'echo ok # explanation'",
        "bash -lc 'echo ok # explanation'",
        "VALUE=$(python3 -c '# explanation' || true\n)",
    ],
)
def test_shell_executable_arguments_are_routed(source: str) -> None:
    assert [f.text for f in scan("a.sh", source, "bash")] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        "sudo python3 -c '# explanation'",
        "sudo -u nobody python3 -c '# explanation'",
        "sudo --user nobody python3 -c '# explanation'",
        "env python3 -c '# explanation'",
        "env POLICY_TEST=1 python3 -c '# explanation'",
        "env -i POLICY_TEST=1 python3 -c '# explanation'",
        "nohup python3 -c '# explanation'",
        "nohup -- python3 -c '# explanation'",
    ],
)
def test_split_runner_interpreter_arguments_are_scanned(source: str) -> None:
    assert [finding.text for finding in scan("a.sh", source, "bash")] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        "sudo --unknown value python3 -c '# explanation'",
        "nohup -x python3 -c '# explanation'",
        "echo '# hidden' | sudo --unknown value python3",
        "echo '# hidden' | nohup -x python3",
        "echo '# hidden' | env --unknown python3",
        "echo '# hidden' | env -S python3",
    ],
)
def test_unknown_split_runner_options_fail_closed(source: str) -> None:
    assert [finding.kind for finding in scan("a.sh", source, "bash")] == ["coverage-error"]


@pytest.mark.parametrize(
    "consumer",
    [
        "$interpreter",
        "${INTERPRETER}",
        '"$1"',
        "cat | $interpreter",
        'ssh "$HOST" python3',
        'ssh host "$COMMAND"',
        'xargs "$OPTIONS" python3',
        'watch "$COMMAND"',
    ],
)
def test_dynamic_pipeline_consumer_fails_closed(consumer: str) -> None:
    findings = scan("a.sh", f"echo 'pass' | {consumer}", "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


def test_dynamic_pipeline_consumer_without_spaces_fails_closed() -> None:
    findings = scan("a.sh", "echo 'pass'|$interpreter", "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


def test_shell_boolean_or_does_not_trigger_pipeline_gate() -> None:
    source = 'if [[ "$RUN_NAME" != "skip" || "$RUN_STATUS" != "completed" ]]; then\n  :\nfi\n'
    assert scan("a.sh", source, "bash") == []


@pytest.mark.parametrize("pattern", ['"$branch"|"$original") ;;', "python|node) ;;"])
def test_case_pattern_alternatives_do_not_trigger_pipeline_gate(pattern: str) -> None:
    source = f'case "$mode" in\n  {pattern}\n  *) ;;\nesac\n'
    assert scan("a.sh", source, "bash") == []


def test_case_body_dynamic_pipeline_remains_visible() -> None:
    source = 'case "$mode" in\n  "$branch") echo code | "$interpreter" ;;\nesac\n'
    assert [finding.kind for finding in scan("a.sh", source, "bash")] == ["coverage-error"]


def test_quoted_pipe_delimiter_does_not_trigger_pipeline_gate() -> None:
    source = 'sed -i -E "s|^[[:space:]]*$${key}[[:space:]]*=.*$$|$${key} = $${value}|" "$$file"'
    assert scan("a.sh", source, "bash") == []


def test_dynamic_later_pipeline_command_does_not_hide_interpreter_input() -> None:
    findings = scan("a.sh", "echo '# hidden' | python3 | $dynamic", "bash")
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# hidden")]


@pytest.mark.parametrize(
    "source",
    [
        "echo '# hidden' | sed 's/x/y/' | python3",
        "echo '# hidden' | sed 's/x/y/' | $dynamic",
    ],
)
def test_piped_unsupported_intermediate_before_interpreter_fails_closed(source: str) -> None:
    findings = scan("a.sh", source, "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


def test_piped_printf_escaped_percent_matches_shell_output() -> None:
    findings = scan("a.sh", "printf 'print(\"%%\")\\n# explanation\\n' | python3", "bash")
    assert [(finding.kind, finding.text, finding.payload) for finding in findings] == [
        ("comment", "# explanation", 'print("%")\n# explanation\n')
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("echo '# explanation' | python3", "# explanation"),
        ("echo '# explanation' | python", "# explanation"),
        ("echo '# explanation' | python3 -", "# explanation"),
        ("echo -n '# explanation' | sh", "# explanation"),
        ("printf '# explanation' | bash", "# explanation"),
        ("printf '%s\\n' '# explanation' | zsh", "# explanation"),
        ("printf '\\043 hidden\\n' | sh", "# hidden"),
        ("echo -e '\\043 hidden' | sh", "# hidden"),
        ("echo -e '\\0043 hidden' | bash", "# hidden"),
        ("echo '# hidden' | /usr/bin/python3", "# hidden"),
        ('echo "# hidden" | "/opt/My Tools/python3"', "# hidden"),
        (r"echo -e '\0443 hidden' | bash", "# hidden"),
        (r"printf '%s\c' '# hidden' | bash", "# hidden"),
        ("echo '# hidden' | env python3", "# hidden"),
        ("echo '# hidden' | env -u HOME python3", "# hidden"),
        ("echo '# hidden' | env --unset=HOME python3", "# hidden"),
        ("echo '# hidden' | env -C /tmp python3", "# hidden"),
        ("echo '# hidden' | sudo python3", "# hidden"),
        ("echo '# hidden' | sudo -u nobody python3", "# hidden"),
        ("echo '# hidden' | nohup python3", "# hidden"),
        ("echo '# hidden' | nohup -- python3", "# hidden"),
        ("echo '# hidden' | cat | python3", "# hidden"),
        ("echo '# hidden' | cat | cat | python3", "# hidden"),
        ("echo '# hidden' | python3 | cat", "# hidden"),
        ("echo '# hidden' | ssh host python3", "# hidden"),
        ("sudo echo '# hidden' | python3", "# hidden"),
        ("env FOO=1 echo '# hidden' | python3", "# hidden"),
        ("echo '# hidden' | sudo env python3", "# hidden"),
        ("echo '# hidden' | env FOO=1 sudo python3", "# hidden"),
        ("echo '# hidden' 1>&1 | bash", "# hidden"),
    ],
)
def test_piped_producer_payloads_reach_stdin_interpreters(source: str, expected: str) -> None:
    findings = scan("a.sh", source, "bash")
    assert [finding.text for finding in findings] == [expected]
    assert all("pipe" in finding.symbol for finding in findings)


def test_ssh_pipeline_skips_option_values_before_remote_command() -> None:
    findings = scan("a.sh", "echo '# hidden' | ssh -i /opt/python3 host python3", "bash")
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# hidden")]


def test_ssh_single_string_stdin_interpreter_is_scanned() -> None:
    findings = scan("a.sh", "echo '# hidden' | ssh host 'python3 -'", "bash")
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# hidden")]


def test_ssh_pipeline_with_key_path_but_no_remote_command_fails_closed() -> None:
    findings = scan("a.sh", "echo '# hidden' | ssh -i /opt/python3 host", "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


def test_ssh_pipeline_without_stdin_does_not_scan_remote_input() -> None:
    assert scan("a.sh", "echo '# hidden' | ssh -n host python3", "bash") == []


@pytest.mark.parametrize("runner", ["watch -n 1 python3", "watch 'python3 -'", "xargs 'python3 -'"])
def test_runner_pipeline_to_stdin_interpreter_fails_closed(runner: str) -> None:
    findings = scan("a.sh", f"echo '# hidden' | {runner}", "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


@pytest.mark.parametrize(
    "source",
    ['sudo "$COMMAND" | python3', 'env COMMAND="$COMMAND" echo "# hidden" | python3'],
)
def test_dynamic_wrapped_piped_producer_fails_closed(source: str) -> None:
    assert [finding.kind for finding in scan("a.sh", source, "bash")] == ["coverage-error"]


def test_piped_interpreter_masking_preserves_trailing_shell_comment() -> None:
    findings = scan("a.sh", "echo 'pass' | python3 # explanation", "bash")
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# explanation")]


def test_piped_printf_format_is_evaluated() -> None:
    assert scan("a.sh", "printf '%s\\n' 'pass' | python3", "bash") == []


@pytest.mark.parametrize(
    "source",
    [
        "echo '# hidden' | python3 > /dev/null",
        "echo '# hidden' | python3 2>/dev/null",
        "echo '# hidden' 2>/dev/null | python3",
    ],
)
def test_piped_unrelated_redirections_preserve_stdin(source: str) -> None:
    findings = scan("a.sh", source, "bash")
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# hidden")]


def test_piped_consumer_stdin_redirection_fails_closed() -> None:
    findings = scan("a.sh", "echo '# hidden' | python3 < /dev/null", "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


def test_piped_node_source_reports_javascript_comment() -> None:
    findings = scan_sources(ROOT, {"a.sh": b"echo '// explanation' | node"}, policy())
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "// explanation")]


@pytest.mark.parametrize(
    "source",
    [
        "echo 'SELECT 1 -- hidden' | psql",
        "echo 'SELECT 1 -- hidden' | psql --file=-",
        "echo 'SELECT 1 -- hidden' | sqlite3 benchmark.db",
        "echo 'SELECT 1 -- hidden' | duckdb benchmark.db",
        "echo 'SELECT 1 -- hidden' | sqlite3 -cmd 'SELECT 0' benchmark.db",
    ],
)
def test_piped_sql_client_stdin_reports_comments(source: str) -> None:
    findings = scan_sources(ROOT, {"a.sh": source.encode()}, policy())
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "-- hidden")]


@pytest.mark.parametrize(
    "source",
    [
        "echo 'SELECT 1 -- hidden' | psql -f queries.sql",
        "echo 'SELECT 1 -- hidden' | sqlite3 -no-stdin benchmark.db",
        "echo 'SELECT 1 -- hidden' | duckdb benchmark.db 'SELECT 1'",
        "echo 'SELECT 1 -- hidden' | psql --help",
        "echo 'SELECT 1 -- hidden' | sqlite3 -help",
        "echo 'SELECT 1 -- hidden' | duckdb -version",
    ],
)
def test_piped_sql_clients_with_other_input_do_not_scan_pipe(source: str) -> None:
    assert scan_sources(ROOT, {"a.sh": source.encode()}, policy()) == []


@pytest.mark.parametrize(
    "source",
    [
        'echo "$code" | python3',
        "echo hi $name | bash",
        "printf '%s\\n' \"$code\" | python3",
        "printf '%d\\n' 1 | python3",
        "echo x | perl",
        r"echo -e '\e hidden' | bash",
        r"echo -e '\E hidden' | bash",
        "echo x | ruby",
    ],
)
def test_piped_dynamic_or_unmodeled_stdin_fails_closed(source: str) -> None:
    assert [f.kind for f in scan("a.sh", source, "bash")] == ["coverage-error"]


@pytest.mark.parametrize(
    "source",
    [
        "echo hi | grep x",
        "echo '# data' | python3 script.py",
        "echo '# data' | python3 -c 'pass'",
        "cat file | python3 -",
        "echo x | perl script.pl",
        "printf -v out '# data' | python3",
    ],
)
def test_piped_non_stdin_programs_stay_data(source: str) -> None:
    assert scan("a.sh", source, "bash") == []


@pytest.mark.parametrize("option", ["-O", "+O"])
def test_piped_bash_shopt_option_is_not_treated_as_script_operand(option: str) -> None:
    findings = scan("a.sh", f"echo '# hidden' | bash {option} extglob", "bash")
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# hidden")]


def test_piped_xargs_stdin_interpreter_fails_closed() -> None:
    findings = scan("a.sh", "echo '# hidden' | xargs -a /dev/null python3 -", "bash")
    assert [finding.kind for finding in findings] == ["coverage-error"]


@pytest.mark.parametrize(
    ("source", "text"),
    [
        ("ssh host \"python3 -c '# explanation'\"", "# explanation"),
        ("ssh -p 22 host \"python3 -c '# explanation'\"", "# explanation"),
        ("watch \"bash -c 'echo ok # explanation'\"", "# explanation"),
        ("watch -n 1 \"bash -c 'echo ok # explanation'\"", "# explanation"),
        ("sudo \"python3 -c '# explanation'\"", "# explanation"),
        ("nohup \"python3 -c '# explanation'\"", "# explanation"),
        ("xargs -I{} \"sh -c 'echo ok # explanation'\"", "# explanation"),
        ("env FOO=bar \"python3 -c '# explanation'\"", "# explanation"),
        ('ssh host "echo ok # bare"', "# bare"),
        ('ssh host "true # hidden\n/usr/bin/python3"', "# hidden"),
    ],
)
def test_runner_command_strings_are_scanned(source: str, text: str) -> None:
    findings = scan("a.sh", source, "bash")
    assert [f.text for f in findings] == [text]
    assert all("runner" in f.symbol for f in findings)


def test_split_runner_commands_still_resolve_without_recursion() -> None:
    findings = scan("a.sh", "ssh host python3 -c '# split'", "bash")
    assert [(f.kind, f.text) for f in findings] == [("comment", "# split")]
    assert all("runner" not in f.symbol for f in findings)


@pytest.mark.parametrize(
    "source",
    [
        "ssh host ls -l",
        "sudo make install",
        'watch -n 1 "echo ok"',
        'ssh host "ls -l"',
    ],
)
def test_runner_commands_without_comments_stay_clean(source: str) -> None:
    assert scan("a.sh", source, "bash") == []


@pytest.mark.parametrize(
    "source",
    [
        "bash -e -o pipefail -c 'echo ok # explanation'",
        "bash +o pipefail -c 'echo ok # explanation'",
        "python3 -W ignore -X dev -c '# explanation'",
        "env -u UNUSED TOKEN=value /usr/bin/python3 -c '# explanation'",
        "uv run --with pkg -- /usr/bin/python3 -c '# explanation'",
    ],
)
def test_shell_uses_shared_interpreter_option_semantics(source: str) -> None:
    assert [finding.text for finding in scan("a.sh", source, "bash")] == ["# explanation"]


@pytest.mark.parametrize(
    "source",
    [
        "python3 -m pytest -c '# input data'",
        "python3 probe.py -c '# input data'",
        "uv tree python3 -c '# input data'",
        "pytest python3 -c '# input data'",
    ],
)
def test_shell_application_arguments_are_not_executable_source(source: str) -> None:
    assert not scan("a.sh", source, "bash")


@pytest.mark.parametrize(
    "source",
    [
        "python3 --unknown -c '# explanation'",
        'bash "$OPTIONS" -c "echo ok # explanation"',
        "env --unknown python3 -c '# explanation'",
        "uv run --module python3 -c '# input data'",
        'env -S "python3 -c" "# explanation"',
    ],
)
def test_shell_unresolved_interpreter_options_fail_visibly(source: str) -> None:
    assert [finding.kind for finding in scan("a.sh", source, "bash")] == ["coverage-error"]


@pytest.mark.parametrize("source", ["# explanation", "echo ok # explanation", "echo ok # explanation\n"])
def test_shell_comments_at_end_of_input(source: str) -> None:
    findings = scan("a.sh", source, "bash")
    assert [(finding.line, finding.text) for finding in findings] == [(1, "# explanation")]
    assert not scan("a.sh", 'printf "%s" "# data"', "bash")


def test_shell_dynamic_execution_requires_adapter() -> None:
    assert scan("a.sh", 'python -c "$code"', "bash")[0].kind == "coverage-error"
    assert not scan("a.sh", 'printf "%s" "eval # input data"', "bash")


@pytest.mark.skipif(not (ROOT / "_project/scripts/dependency_audit").is_dir(), reason=RELEASE_TREE_SKIP)
@pytest.mark.parametrize("module_name", ["check_deps", "scan_imports"])
def test_markdown_parser_dependency_is_backed_by_import_sites(module_name: str, tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        module_name, ROOT / "_project/scripts/dependency_audit" / f"{module_name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    collect = getattr(module, "_collect_python_imports", None) or module.collect_python_imports
    uses = getattr(module, "_package_uses", None) or module.package_uses
    script = tmp_path / "consumer.py"
    script.write_text("from markdown_it import MarkdownIt\n", encoding="utf-8")
    assert uses("markdown-it-py", collect(tmp_path, ["consumer.py"])) == ["consumer.py:1"]
    script.write_text('data = "from markdown_it import MarkdownIt"\n', encoding="utf-8")
    assert not uses("markdown-it-py", collect(tmp_path, ["consumer.py"]))
    assert not uses("markdown-it-py", {})


def test_opaque_fixture_permission_changes_with_contributing_consumer_code() -> None:
    source = "code = input()\nexec(code)"
    finding = python_findings("a.py", source)[0]
    registered = policy(
        exceptions=[exception(finding.text, kind="fixture", payload=finding.payload, finding_kind="payload-error")]
    )
    assert allowed(finding, registered, source)
    changed = python_findings("a.py", source + '\ncode_input = "# new explanation"')[0]
    assert changed.text == finding.text
    assert changed.payload != finding.payload
    assert not allowed(changed, registered, source)


@pytest.mark.parametrize("node_type", [ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef])
def test_consumer_digest_ignores_absent_empty_type_parameters(node_type: type[ast.AST]) -> None:
    from comment_syntax import python_consumer_digest

    node: Any = node_type()
    vars(node)["_fields"] = tuple(name for name in node_type._fields if name != "type_params")
    tree = ast.Module(body=[node], type_ignores=[])
    before = python_consumer_digest(tree)
    vars(node)["_fields"] = (*node._fields, "type_params")
    node.type_params = []
    assert python_consumer_digest(tree) == before
    node.type_params = [ast.Name(id="T", ctx=ast.Load())]
    assert python_consumer_digest(tree) != before


def test_consumer_digest_has_stable_python_version_encoding() -> None:
    from comment_syntax import python_consumer_digest

    tree = ast.parse("def consume(value):\n    return value + 1\n")
    assert python_consumer_digest(tree) == "sha256:c6aaea25c78f8f6fdbf83d97c11fe1be21e859156b678d34cfbcc79f8c261c69"


SCOPED_BASE = """\
import os
import subprocess
import sys

CMD = ["tool", "--flag"]
CONFIG = make_config()


def helper(value):
    return value


@marker("one")
def consumer(code):
    subprocess.run([sys.executable, "-c", code, *CMD, CONFIG.mode, helper("a")])


def unrelated():
    return 1
"""


def scoped_payload(source: str) -> str:
    findings = [f for f in python_findings("t.py", source) if f.kind == "payload-error"]
    assert len(findings) == 1
    assert findings[0].payload is not None
    return findings[0].payload


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.replace("return 1", "return 2"),
        lambda s: s + "\n\ndef another():\n    return os.getcwd()\n",
        lambda s: s + "\n\nclass Other:\n    value = 3\n",
        lambda s: s.replace("def unrelated():", "# note\ndef unrelated(extra=None):"),
        lambda s: s + "\n\nOTHER = [1, 2]\n",
        lambda s: "import pytest\n" + s + '\n\n@pytest.mark.slow\ndef test_other():\n    subprocess.run(["echo"])\n',
        lambda s: s + "\n\ndef sink(items):\n    items.append(1)\n",
        lambda s: s + "\n\ndef shadow(helper):\n    CMD = []\n    CMD.append(helper)\n    return CMD\n",
        lambda s: s + "\n\ndef test_patch(monkeypatch):\n    monkeypatch.setattr(sys, 'executable', 'x')\n",
    ],
    ids=[
        "body",
        "new-function",
        "new-class",
        "signature",
        "new-global",
        "decorated-test",
        "mutating-helper-not-called",
        "local-shadow",
        "monkeypatch-reverted",
    ],
)
def test_scoped_digest_ignores_unrelated_edits(edit: Any) -> None:
    assert scoped_payload(edit(SCOPED_BASE)) == scoped_payload(SCOPED_BASE)


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.replace('"-c", code', '"-c", code, "x"'),
        lambda s: s.replace('@marker("one")', '@marker("two")'),
        lambda s: s.replace("def consumer(code):", "def consumer(code, extra=1):"),
        lambda s: s.replace('CMD = ["tool", "--flag"]', 'CMD = ["tool", "--other"]'),
        lambda s: s.replace("CONFIG = make_config()", "CONFIG = make_config(1)"),
        lambda s: s.replace("    return value\n", "    return value + 1\n"),
        lambda s: s.replace("import sys\n", "import sys as system\n"),
        lambda s: s + '\nCMD[0] = "other"\n',
        lambda s: s + '\nCONFIG.mode = "other"\n',
        lambda s: s + '\nCMD.append("late")\n',
        lambda s: s + "\nregister(CMD)\n",
        lambda s: s + '\nif os.name:\n    CMD += ["x"]\n',
        lambda s: s + '\n\ndef mutate():\n    CMD.append("x")\n',
        lambda s: s + '\n\ndef mutate():\n    CONFIG.mode = "x"\n',
        lambda s: s + "\n\ndef mutate():\n    global CMD\n    CMD = []\n",
        lambda s: s + '\n\ndef mutate():\n    sys.executable = "x"\n',
        lambda s: s + "\n\n@register(CMD)\ndef decorated():\n    return 1\n",
        lambda s: s + '\n\ndef sink(items):\n    items.append("x")\n\n\ndef init():\n    sink(CMD)\n\n\ninit()\n',
        lambda s: s + '\n\ndef init():\n    alias = CMD\n    alias.append("x")\n\n\ninit()\n',
        lambda s: s + '\n\ndef init(items=CMD):\n    items.append("x")\n\n\ninit()\n',
        lambda s: s + "\nsetattr(CONFIG, 'mode', 'x')\n",
        lambda s: s + "\n\ndef get():\n    return CMD\n\n\nget().append('x')\n",
        lambda s: (
            s
            + "\n\nclass Holder:\n    def __init__(self):\n        self.items = CMD\n\n    def go(self):\n        self.items.append('x')\n"
        ),
        lambda s: (
            s
            + "\n\ndef run(function):\n    function()\n    return function\n\n\n@run\ndef init():\n    CMD.append('x')\n"
        ),
        lambda s: s + "\n\ndef init(module):\n    module.CMD = ['x']\n",
        lambda s: s + "\n\ndef init():\n    sys.executable.replace('a', 'b')\n\n\ninit()\n",
        lambda s: s + "\n\ndef reader():\n    return CMD\n",
        lambda s: s + "\n\ndef init(hook):\n    hook(sys)\n",
    ],
    ids=[
        "consumer",
        "decorator",
        "default",
        "global",
        "global-call",
        "helper",
        "import",
        "module-subscript-target",
        "module-attribute-target",
        "module-method-call",
        "module-call-argument",
        "module-compound",
        "function-method-call",
        "function-attribute-store",
        "global-declaration",
        "imported-attribute-store",
        "decorator-argument",
        "mutation-through-helper",
        "mutation-through-alias",
        "mutation-through-default",
        "setattr",
        "mutation-through-return",
        "mutation-through-instance",
        "mutation-through-decorator-call",
        "attribute-name-collision",
        "method-call-on-imported-attribute",
        "shared-reader",
        "imported-module-escapes",
    ],
)
def test_scoped_digest_tracks_what_the_consumer_reads(edit: Any) -> None:
    assert scoped_payload(edit(SCOPED_BASE)) != scoped_payload(SCOPED_BASE)


INDIRECT_HEAD = "import os\nimport subprocess\nimport sys\nimport pytest\nfrom pathlib import Path\nimport config\n"
INDIRECT_CONSUME = "def consume(code):\n    subprocess.run([sys.executable, '-c', code, *CMD, str(ROOT)])\n"
INDIRECT_STATE = (
    INDIRECT_HEAD + "CMD = ['a']\nROOT = Path('/a')\n\n\ndef init():\n    CMD.append('a')\n\n\n" + INDIRECT_CONSUME
)
INDIRECT_IMPORTED = INDIRECT_HEAD + "from config import CMD\nROOT = Path('/a')\n\n\n" + INDIRECT_CONSUME
INDIRECT_ENVIRON = (
    "import os\nimport subprocess\nimport sys\nfrom os import environ\n\n\n"
    "def consume(code):\n    subprocess.run([sys.executable, code, os.environ['TOOL']])\n"
)
INDIRECT_FIXTURE = (
    INDIRECT_HEAD
    + "CMD = ['a']\n\n\n@pytest.fixture\ndef cfg():\n    return CMD\n\n\n"
    + "def test_consume(cfg, code):\n    subprocess.run([sys.executable, code, *cfg])\n"
)
INDIRECT_CWD = INDIRECT_HEAD + "CMD = ['a']\nROOT = Path.cwd()\n\n\n" + INDIRECT_CONSUME
INDIRECT_CHDIR = (
    "import os\nimport subprocess\nimport sys\nfrom os import chdir\n\n\n"
    "def consume(code):\n    subprocess.run([sys.executable, code, os.getcwd()])\n"
)
INDIRECT_ADD = INDIRECT_HEAD + "from config import CMD, add\nROOT = Path('/a')\n\n\n" + INDIRECT_CONSUME
INDIRECT_MUTATOR = (
    INDIRECT_HEAD
    + "from config import CMD\nROOT = Path('/a')\n\n\ndef init():\n    config.CMD.append('a')\n\n\n"
    + INDIRECT_CONSUME
)
INDIRECT_CLASS = (
    INDIRECT_HEAD
    + "ROOT = Path('/a')\n\n\nclass H:\n    items = ['a']\n\n\n"
    + "def consume(code):\n    subprocess.run([sys.executable, code, *H.items, str(ROOT)])\n"
)


@pytest.mark.parametrize(
    ("base", "suffix"),
    [
        (INDIRECT_STATE, "\n\ninit()\n"),
        (INDIRECT_STATE, "\n\ndef test_other():\n    init()\n"),
        (INDIRECT_STATE, "\n\nclass Holder:\n    init()\n"),
        (INDIRECT_STATE, "\n\ndef test_other():\n    [CMD.append('X') for CMD in [CMD]]\n"),
        (INDIRECT_STATE, "\n\nclass Holder:\n    CMD.append('X')\n    CMD = 1\n"),
        (INDIRECT_STATE, "\n\ndef test_other():\n    Path.__str__ = None\n"),
        (INDIRECT_STATE, "\nPath.__str__ = lambda self: 'X'\n"),
        (INDIRECT_STATE, "\nos.chdir('/tmp/X')\n"),
        (INDIRECT_STATE, "\nPath('s.py').write_text('X')\n"),
        (INDIRECT_IMPORTED, "\nCMD.append('X')\n"),
        (INDIRECT_IMPORTED, "\n\ndef other():\n    CMD.append('X')\n"),
        (INDIRECT_IMPORTED, "\n\ndef other():\n    config.CMD.append('X')\n"),
        (INDIRECT_ENVIRON, "\n\ndef other():\n    environ['TOOL'] = 'X'\n"),
        (INDIRECT_FIXTURE, "\n\ndef test_other(cfg):\n    cfg.append('X')\n"),
        (INDIRECT_CWD, "\n\ndef other():\n    return str(ROOT)\n"),
        (SCOPED_BASE, "\n\ndef other():\n    os.chdir('/tmp/X')\n"),
        (SCOPED_BASE, "\n\ndef other():\n    os.environ['TOOL'] = 'X'\n"),
        (SCOPED_BASE, "\n\ndef other():\n    os.environ.update(TOOL='X')\n"),
        (SCOPED_BASE, "\n\ndef other():\n    sys.path.insert(0, 'x')\n"),
        (SCOPED_BASE, "\n\ndef other():\n    subprocess.run = None\n"),
        (INDIRECT_CHDIR, "\n\ndef _unused(_=chdir('/tmp/X')):\n    pass\n"),
        (INDIRECT_CHDIR, "\n\nclass K(chdir('/tmp/X') or object):\n    pass\n"),
        (INDIRECT_CHDIR, "\n\nclass K:\n    def m(self, _=chdir('/tmp/X')):\n        pass\n"),
        (INDIRECT_ADD, "\n\ndef _unused(_=add('X')):\n    pass\n"),
        (INDIRECT_ADD, "\n\n@add('X')\nclass K:\n    pass\n"),
        (INDIRECT_MUTATOR, "\n\ndef test_other():\n    init()\n"),
        (INDIRECT_CLASS, "\n\ndef test_other():\n    h = H()\n    h.items.append('X')\n"),
    ],
    ids=[
        "import-time-call",
        "call-from-another-test",
        "class-body-call",
        "comprehension-iterable",
        "class-body-lookup",
        "store-into-imported-class",
        "import-time-store-into-imported-class",
        "import-time-chdir",
        "import-time-file-write",
        "imported-object-method-call",
        "imported-object-in-function",
        "same-object-through-module",
        "from-import-of-read-attribute",
        "stateful-fixture-shared",
        "environment-dependent-constant",
        "chdir-in-another-test",
        "environment-store-in-another-test",
        "environment-update-in-another-test",
        "path-insert-in-another-test",
        "imported-attribute-store-in-another-test",
        "default-argument-chdir",
        "class-base-chdir",
        "method-default-chdir",
        "default-argument-imported-mutator",
        "class-decorator-imported-mutator",
        "call-of-function-mutating-imported-data",
        "instance-mutates-class-attribute",
    ],
)
def test_scoped_digest_tracks_indirect_state_channels(base: str, suffix: str) -> None:
    assert scoped_payload(base + suffix) != scoped_payload(base)


def test_scoped_digest_ignores_unrelated_logging_helpers() -> None:
    base = "import logging\n" + SCOPED_BASE + "\nlogger = logging.getLogger(__name__)\n"
    changed = base + "\n\ndef note(value):\n    logger.debug('value')\n    return value + 1\n"
    assert scoped_payload(changed) == scoped_payload(base)


ALIAS_BASE = (
    "import subprocess\nimport sys\nfrom types import SimpleNamespace\n\nCFG = SimpleNamespace(opts=['a'])\n\n\n"
    "def test_consume(code):\n    subprocess.run([sys.executable, code, *CFG.opts])\n"
)
IMPORTED_BASE = (
    "import subprocess\nimport sys\nfrom config import CMD, SETTINGS, dataclass, partial\n\n\n"
    "def consume(code):\n    subprocess.run([sys.executable, code, *CMD, SETTINGS.cmd])\n"
)


@pytest.mark.parametrize(
    ("base", "suffix"),
    [
        (ALIAS_BASE, "\nOPTS = CFG.opts\n\n\ndef test_other():\n    OPTS.append('X')\n"),
        (ALIAS_BASE, "\n\ndef test_other():\n    o = CFG.opts\n    o.append('X')\n"),
        (ALIAS_BASE, "\n\ndef get_opts():\n    return CFG.opts\n\n\ndef test_other():\n    get_opts().append('X')\n"),
        (ALIAS_BASE, "\n\ndef init():\n    o = CFG.opts\n    o.append('X')\n\n\ndef test_other():\n    init()\n"),
        (SCOPED_BASE, "\nadd = CMD.append\n\n\ndef test_other():\n    add('X')\n"),
        (IMPORTED_BASE, "\ndataclass('X')\n"),
        (IMPORTED_BASE, "\n\ndef _unused(_=partial('X')):\n    pass\n"),
        (IMPORTED_BASE, "\nSETTINGS.patch(cmd='X')\n"),
    ],
    ids=[
        "alias-at-import",
        "alias-in-test",
        "alias-returned",
        "alias-in-helper",
        "bound-method-alias",
        "unrelated-import-named-dataclass",
        "unrelated-import-named-partial",
        "attribute-named-patch",
    ],
)
def test_scoped_digest_tracks_aliases_and_look_alike_calls(base: str, suffix: str) -> None:
    assert scoped_payload(base + suffix) != scoped_payload(base)


def test_scoped_digest_hashes_only_the_header_of_an_effectful_definition() -> None:
    base = SCOPED_BASE + "\n\ndef test_other(argument=register_thing()):\n    return 1\n"
    assert scoped_payload(base.replace("return 1\n", "return 2\n")) == scoped_payload(base)
    assert scoped_payload(base.replace("register_thing", "register_other")) != scoped_payload(base)


G_BASE = (
    "import subprocess\nimport sys\nfrom config import CMD, add\n\n\ndef run_now(f):\n    f()\n    return f\n\n\n"
    "def factory(value):\n    def decorate(f):\n        f()\n        return f\n\n    return decorate\n\n\n"
    "def consume(code):\n    subprocess.run([sys.executable, code, *CMD])\n"
)
G_MODULE = (
    "import subprocess\nimport sys\nimport config\n\n\n"
    "def consume(code):\n    subprocess.run([sys.executable, code, *config.CMD])\n"
)


@pytest.mark.parametrize(
    "source",
    [
        G_BASE + "\n\n@run_now\ndef init():\n    add('X')\n",
        G_BASE + "\n\n@factory(1)\ndef init():\n    add('X')\n",
        G_BASE + "\n\nclass K:\n    def m():\n        add('X')\n\n    m()\n",
        G_MODULE + "\nOPTS = config.CMD\n\n\ndef test_other():\n    OPTS.append('X')\n",
        G_MODULE + "\n\ndef get():\n    return config.CMD\n\n\ndef test_other():\n    get().append('X')\n",
        SCOPED_BASE + "\nadd = CMD.append\n\n\ndef test_other():\n    add('X')\n",
    ],
    ids=[
        "decorator-runs-body",
        "decorator-factory-runs-body",
        "class-body-calls-method",
        "imported-attribute-alias",
        "imported-attribute-getter",
        "called-data-alias",
    ],
)
def test_scoped_digest_covers_bodies_reached_indirectly(source: str) -> None:
    assert scoped_payload(source) != scoped_payload(source.replace("'X'", "'Y'"))


CALLER_BASE = (
    "import subprocess\nimport sys\n\nCOMMAND = 'print(1)'\n\n\n"
    "def run(code):\n    subprocess.run([sys.executable, '-c', code])\n\n\n"
    "def test_caller():\n    run(COMMAND)\n\n\n"
    "def test_method():\n    Runner().go('x')\n\n\n"
    "class Runner:\n    def go(self, code):\n        subprocess.run([sys.executable, code])\n\n\n"
    "def unrelated():\n    return 1\n"
)


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.replace("run(COMMAND)", "run(COMMAND + '; evil')"),
        lambda s: s.replace("COMMAND = 'print(1)'", "COMMAND = 'print(2)'"),
        lambda s: s.replace("Runner().go('x')", "Runner().go('y')"),
    ],
    ids=["caller-argument", "value-the-caller-builds", "method-caller"],
)
def test_scoped_digest_includes_callers_of_a_parameter_payload(edit: Any) -> None:
    findings = [f for f in python_findings("t.py", CALLER_BASE) if f.kind == "payload-error"]
    assert len(findings) == 2
    changed = [f for f in python_findings("t.py", edit(CALLER_BASE)) if f.kind == "payload-error"]
    assert [f.payload for f in changed] != [f.payload for f in findings]


HEAD_RUN = "import subprocess\nimport sys\n\n\n"


@pytest.mark.parametrize(
    "source",
    [
        HEAD_RUN + "def run(code):\n    subprocess.run([sys.executable, code])\n\n\ndef helper(x):\n    run(x)\n\n\n"
        "def test_a():\n    helper('evil')\n",
        HEAD_RUN + "def run(code):\n    subprocess.run([sys.executable, code])\n\n\ndef h1(x):\n    run(x)\n\n\n"
        "def h2(x):\n    h1(x)\n\n\ndef h3(x):\n    h2(x)\n\n\ndef test_a():\n    h3('evil')\n",
        HEAD_RUN + "class Job:\n    def __init__(self, command):\n        self.command = command\n\n"
        "    def run(self):\n        subprocess.run([sys.executable, self.command])\n\n\n"
        "def test_a():\n    Job('evil').run()\n",
        HEAD_RUN + "from dataclasses import dataclass\n\n\n@dataclass\nclass Job:\n    command: str\n\n"
        "    def run(self):\n        subprocess.run([sys.executable, self.command])\n\n\n"
        "def test_a():\n    Job('evil').run()\n",
    ],
    ids=["two-hop", "three-hop", "constructor-state", "dataclass-field"],
)
def test_scoped_digest_follows_callers_transitively_and_through_instances(source: str) -> None:
    def payloads(text: str) -> list[str | None]:
        return [f.payload for f in python_findings("t.py", text) if f.kind == "payload-error"]

    assert payloads(source) and payloads(source.replace("evil", "other")) != payloads(source)
    assert payloads(source + "\n\ndef unrelated():\n    return 1\n") == payloads(source)
    assert payloads(source + "\n\ndef unrelated():\n    return 1\n".replace("1", "2")) == payloads(source)


def test_scoped_digest_falls_back_on_dynamic_dispatch_to_callers() -> None:
    from comment_syntax import python_consumer_digest

    source = (
        HEAD_RUN + "def run(code):\n    subprocess.run([sys.executable, code])\n\n\n"
        "def test_a(name):\n    getattr(sys.modules, name)('x')\n    run('x')\n"
    )
    assert scoped_payload(source) == python_consumer_digest(ast.parse(source))


def test_scoped_digest_for_a_parameter_payload_ignores_unrelated_edits() -> None:
    before = [f.payload for f in python_findings("t.py", CALLER_BASE) if f.kind == "payload-error"]
    after = [
        f.payload
        for f in python_findings("t.py", CALLER_BASE.replace("return 1", "return 2"))
        if f.kind == "payload-error"
    ]
    assert before == after


def test_scoped_digest_ignores_dataclass_fields() -> None:
    base = (
        "import subprocess\nimport sys\nfrom dataclasses import dataclass, field\n\n\n@dataclass\nclass Result:\n"
        "    items: list[str] = field(default_factory=list)\n\n\n"
        "def consume(code):\n    subprocess.run([sys.executable, code])\n    return Result()\n"
    )
    assert scoped_payload(base + "\n\ndef other():\n    return Result()\n") == scoped_payload(base)


def test_scoped_digest_does_not_treat_class_references_as_mutation() -> None:
    base = (
        "import subprocess\nimport sys\n\n\nclass Failure(Exception):\n    pass\n\n\nclass Sub(Failure):\n    pass\n\n\n"
        "def consume(code):\n    try:\n        subprocess.run([sys.executable, code])\n    except Sub:\n        pass\n"
    )
    changed = base + "\n\ndef other():\n    try:\n        return 1\n    except Failure:\n        return 2\n"
    assert scoped_payload(changed) == scoped_payload(base)


def test_scoped_digest_falls_back_for_an_aliased_fixture_decorator() -> None:
    from comment_syntax import python_consumer_digest

    source = (
        "import subprocess\nimport sys\nfrom pytest import fixture as fx\n\nNAME = 'work'\n\n\n"
        "@fx(name=NAME)\ndef anything():\n    return ['a']\n\n\n"
        "def test_consume(work, code):\n    subprocess.run([sys.executable, code, *work])\n"
    )
    assert scoped_payload(source) == python_consumer_digest(ast.parse(source))


def test_scoped_digest_covers_the_whole_enclosing_class() -> None:
    base = (
        "import subprocess\nimport sys\n\n\nclass Suite:\n    mode = 'a'\n\n"
        "    def run(self, code):\n        subprocess.run([sys.executable, '-c', code, self.mode])\n\n"
        "    def other(self):\n        return 1\n\n\ndef unrelated():\n    return 1\n"
    )
    assert scoped_payload(base.replace("def unrelated():\n    return 1", "def unrelated():\n    return 2")) == (
        scoped_payload(base)
    )
    assert scoped_payload(base.replace("mode = 'a'", "mode = 'b'")) != scoped_payload(base)
    assert scoped_payload(base.replace("def other(self):\n        return 1", "def other(self):\n        return 2")) != (
        scoped_payload(base)
    )
    subclass = base + "\n\nclass Derived(Suite):\n    mode = 'c'\n"
    assert scoped_payload(subclass) != scoped_payload(base)
    assert scoped_payload(subclass.replace("'c'", "'d'")) != scoped_payload(subclass)


def test_scoped_digest_covers_fixtures_hooks_and_closures() -> None:
    base = (
        "import subprocess\nimport sys\nimport pytest\n\n\n"
        "@pytest.fixture(name='work')\ndef make_work():\n    return ['a']\n\n\n"
        "@pytest.fixture(autouse=True)\ndef env():\n    return 1\n\n\n"
        "def setup_module():\n    return 1\n\n\n"
        "def consume(work, code):\n    def inner():\n        return work\n    subprocess.run([sys.executable, code, *inner()])\n"
        "\n\ndef unrelated():\n    return 1\n"
    )
    before = scoped_payload(base)
    assert scoped_payload(base.replace("return ['a']", "return ['b']")) != before
    assert scoped_payload(base.replace("def env():\n    return 1", "def env():\n    return 2")) != before
    assert (
        scoped_payload(base.replace("def setup_module():\n    return 1", "def setup_module():\n    return 2")) != before
    )
    assert scoped_payload(base.replace("def unrelated():\n    return 1", "def unrelated():\n    return 2")) == before


@pytest.mark.parametrize("scope", ["module", "function"])
def test_scoped_digest_covers_tests_sharing_a_longer_lived_fixture(scope: str) -> None:
    base = (
        "import subprocess\nimport sys\nimport pytest\n\n\n"
        f"@pytest.fixture(scope='{scope}')\ndef repo():\n    return []\n\n\n"
        "def consume(repo, code):\n    subprocess.run([sys.executable, code, *repo])\n\n\n"
        "def sibling(repo):\n    return 1\n"
    )
    changed = base.replace("return 1\n", "return 2\n")
    assert (scoped_payload(changed) != scoped_payload(base)) is (scope == "module")


@pytest.mark.parametrize(
    "suffix",
    [
        "\nglobals()['CMD'] = ['X']\n",
        "\nfrom sys import modules\nmodules[__name__].CMD = ['X']\n",
        "\nimport builtins\nbuiltins.CMD = ['X']\n",
        "\nimport importlib\nimportlib.import_module(__name__).CMD = ['X']\n",
        "\nimport pytest\nNAME = 'work'\n\n\n@pytest.fixture(name=NAME)\ndef anything():\n    return ['X']\n",
        "\nimport pytest\nauto = pytest.fixture(autouse=True)(sink)\n",
        "\ndef pick(request, name):\n    return request.getfixturevalue(name)\n",
    ],
    ids=[
        "globals",
        "sys-modules-name",
        "builtins",
        "import-module",
        "fixture-name-expression",
        "fixture-by-assignment",
        "dynamic-fixture-lookup",
    ],
)
def test_scoped_digest_falls_back_when_the_namespace_is_reachable_indirectly(suffix: str) -> None:
    from comment_syntax import python_consumer_digest

    source = SCOPED_BASE + suffix
    assert scoped_payload(source) == python_consumer_digest(ast.parse(source))


@pytest.mark.parametrize(
    "source",
    [
        "from helpers import *\nimport subprocess\nimport sys\n\n\ndef consume(code):\n    subprocess.run([sys.executable, code])\n",
        "import subprocess\nimport sys\n\n\ndef consume(code):\n    subprocess.run([sys.executable, code, *globals()['X']])\n",
        "import subprocess\nimport sys\n\ncode = input()\nsubprocess.run([sys.executable, code])\n",
    ],
    ids=["star-import", "namespace-access", "module-level-consumer"],
)
def test_scoped_digest_falls_back_to_the_whole_module(source: str) -> None:
    from comment_syntax import python_consumer_digest

    assert scoped_payload(source) == python_consumer_digest(ast.parse(source))
    assert scoped_payload(source + "\n\ndef unrelated():\n    return 1\n") != scoped_payload(source)


def test_scoped_digest_matches_registered_entry_across_unrelated_edits() -> None:
    finding = [f for f in python_findings("a.py", SCOPED_BASE) if f.kind == "payload-error"][0]
    registered = policy(
        exceptions=[
            exception(
                finding.text,
                symbol=finding.symbol,
                kind="fixture",
                payload=finding.payload,
                finding_kind="payload-error",
            )
        ]
    )
    assert allowed(finding, registered, SCOPED_BASE)
    unrelated = SCOPED_BASE.replace("return 1", "return 2")
    moved = [f for f in python_findings("a.py", unrelated) if f.kind == "payload-error"][0]
    assert allowed(moved, registered, unrelated)
    changed = SCOPED_BASE.replace('helper("a")', 'helper("b")')
    broken = [f for f in python_findings("a.py", changed) if f.kind == "payload-error"][0]
    assert not allowed(broken, registered, changed)


REVIEW_GATED_POLICY = {"version": 1, "external": [], "exceptions": []}

REVIEW_GATED_SCOPE_POLICY = {
    "version": 1,
    "maintained_roots": [],
    "ownership_rules": [],
    "external_entries": [],
    "format_classes": [],
    "payloads": [],
    "derived_rules": [],
    "consumer_edges": [],
    "directives": [],
    "notices": [],
    "obligations": [],
    "review_dispositions": [],
}

REVIEW_GATED_ENTRY = {
    "path": "a.py",
    "symbol": "",
    "text": "# explanation",
    "kind": "notice",
    "consumer": "a.py",
    "necessity": "Keep the fixture prose.",
    "alternative": "No prose needed.",
    "owner": "comment-cleanup-test",
    "removal": "Remove with the fixture.",
}


def _review_gated_repo(tmp_path: Path) -> str:
    (tmp_path / "quality").mkdir()
    (tmp_path / "quality" / "comment-policy.json").write_text(json.dumps(REVIEW_GATED_POLICY), encoding="utf-8")
    (tmp_path / "quality" / "comment-cleanup-scope.json").write_text(
        json.dumps(REVIEW_GATED_SCOPE_POLICY), encoding="utf-8"
    )
    git_run(tmp_path, "init", "-q")
    git_run(tmp_path, "add", ".")
    git_run(tmp_path, "commit", "-qm", "base")
    base = git_run(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("x = 1  # explanation\n", encoding="utf-8")
    candidate = dict(REVIEW_GATED_POLICY, exceptions=[dict(REVIEW_GATED_ENTRY)])
    (tmp_path / "quality" / "comment-policy.json").write_text(json.dumps(candidate), encoding="utf-8")
    git_run(tmp_path, "add", ".")
    git_run(tmp_path, "commit", "-qm", "head")
    return base


def test_transition_self_registered_exception_fails_without_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _review_gated_repo(tmp_path)
    monkeypatch.setattr(check_comment_policy, "review_covers", lambda root: False)
    assert check_comment_policy.main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1


def test_transition_self_registered_exception_counts_with_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _review_gated_repo(tmp_path)
    monkeypatch.setattr(check_comment_policy, "review_covers", lambda root: True)
    assert check_comment_policy.main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 0


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload


def _review_event(tmp_path: Path, head: str = "a" * 40) -> None:
    import json as json_module

    (tmp_path / "event.json").write_text(
        json_module.dumps({"pull_request": {"number": 1, "head": {"sha": head}}}), encoding="utf-8"
    )


def test_review_covers_needs_event_token_and_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert scope.review_covers(tmp_path) is False


def _review_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str = "a" * 40) -> None:
    _review_event(tmp_path, head)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    import check_comment_cleanup_scope as scope

    monkeypatch.setattr(scope, "scanned_tree_is_reviewed_head", lambda root, head: True)


def _verdict_review(
    state: str = "success",
    head: str = "a" * 40,
    login: str = "benchbox-review",
    account_type: str = "Bot",
    commit: str | None = None,
    review_state: str = "COMMENTED",
    submitted: str = "2026-10-14T00:00:01Z",
    heading: str = "review-verdict",
) -> dict:
    return {
        "user": {"login": login, "type": account_type},
        "commit_id": commit if commit is not None else head,
        "state": review_state,
        "submitted_at": submitted,
        "body": f"### {heading}: {state} for `{head}`\n",
    }


def _gate_status(
    state: str = "success",
    login: str = "benchbox-review[bot]",
    account_type: str = "Bot",
    context: str = "review-gate",
) -> dict:
    return {"context": context, "state": state, "creator": {"login": login, "type": account_type}}


def _review_run() -> dict:
    return {
        "name": "review",
        "status": "completed",
        "conclusion": "success",
        "completed_at": "2026-10-14T00:00:00Z",
        "app": {"slug": "github-actions"},
        "html_url": "https://github.com/o/r/actions/runs/7/job/9",
    }


def _fake_api(
    monkeypatch: pytest.MonkeyPatch,
    reviews: list[dict] | None = None,
    statuses: list[dict] | None = None,
    seen: list[str] | None = None,
) -> None:
    import check_comment_cleanup_scope as scope

    def fake(token: str, path: str):
        if seen is not None:
            seen.append(path)
        if "/pulls/" in path and path.endswith("/reviews?per_page=100&page=1"):
            return reviews if reviews is not None else [_verdict_review()]
        if "/statuses?" in path:
            return statuses if statuses is not None else [_gate_status()]
        if "/check-runs" in path:
            return {"total_count": 1, "check_runs": [_review_run()]}
        if "/actions/runs/" in path:
            return {"path": ".github/workflows/review.yml", "head_sha": "a" * 40, "conclusion": "success"}
        raise AssertionError(path)

    monkeypatch.setattr(scope, "_github_api", fake)


def test_review_covers_with_gate_status_and_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    seen: list[str] = []
    _fake_api(monkeypatch, seen=seen)
    assert scope.review_covers(tmp_path) is True
    assert any("/statuses?" in url and "a" * 40 in url for url in seen)


@pytest.mark.parametrize("heading", ["review-verdict"])
def test_review_covers_reads_the_verdict_heading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heading: str) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    review = _verdict_review(heading=heading)
    status = _gate_status()

    def api(token: str, path: str):
        return [review] if "/reviews?" in path else [status]

    monkeypatch.setattr(scope, "_github_api", api)
    assert scope.review_covers(tmp_path) is True


def _marker_body(state: str = "success", head: str = "a" * 40) -> str:
    return f"### \u2705 SHIP \u00b7 no open findings\n\n<!-- review-verdict: v2 {state} {head} -->\n"


@pytest.mark.parametrize(
    ("body", "covered"),
    [
        (_marker_body(), True),
        (_marker_body("failure"), False),
        (_marker_body(head="b" * 40), False),
        (_marker_body() + _marker_body(), False),
        (f"### review-verdict: success for `{'a' * 40}`\n\n" + f"<!-- review-verdict: v2 success {'a' * 40} -->", True),
        (
            f"### review-verdict: success for `{'a' * 40}`\n\n" + f"<!-- review-verdict: v2 failure {'a' * 40} -->",
            False,
        ),
        (f"### SHIP\n\n<!-- review-verdict: v3 success {'a' * 40} -->\n", False),
        ("### \u2705 SHIP \u00b7 no open findings\n", False),
        ("", False),
    ],
)
def test_review_covers_reads_the_v2_marker_and_fails_closed_without_a_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, covered: bool
) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    review = {**_verdict_review(), "body": body}
    status = _gate_status()

    def api(token: str, path: str):
        return [review] if "/reviews?" in path else [status]

    monkeypatch.setattr(scope, "_github_api", api)
    assert scope.review_covers(tmp_path) is covered


def test_review_covers_rejects_review_check_run_without_gate_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    seen: list[str] = []
    _fake_api(monkeypatch, statuses=[], seen=seen)
    assert scope.review_covers(tmp_path) is False
    assert not any("/check-runs" in url or "/actions/runs/" in url for url in seen)


@pytest.mark.parametrize(
    "statuses",
    [
        [],
        [_gate_status(state="failure")],
        [_gate_status(state="pending")],
        [_gate_status(login="someone-else")],
        [_gate_status(login="github-actions[bot]")],
        [_gate_status(account_type="User")],
        [_gate_status(context="review")],
        [_gate_status(state="failure"), _gate_status()],
    ],
)
def test_review_covers_rejects_unsound_gate_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statuses: list[dict]
) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(monkeypatch, statuses=statuses)
    assert scope.review_covers(tmp_path) is False


def test_review_covers_uses_newest_gate_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(monkeypatch, statuses=[_gate_status(), _gate_status(state="failure")])
    assert scope.review_covers(tmp_path) is True


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([_gate_status(login="someone-else"), _gate_status(state="failure")], False),
        ([_gate_status(login="someone-else", state="failure"), _gate_status()], True),
        ([_gate_status(account_type="User"), _gate_status(state="failure")], False),
    ],
)
def test_review_covers_ignores_a_gate_status_the_app_did_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statuses: list[dict], expected: bool
) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    pages = {"statuses": statuses, "reviews": [_verdict_review()]}

    def api(token: str, path: str) -> list[dict]:
        return pages["statuses" if "/statuses?" in path else "reviews"]

    monkeypatch.setattr(scope, "_github_api", api)
    assert scope.review_covers(tmp_path) is expected


def test_review_covers_fails_closed_on_api_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_event(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def fail(token: str, path: str):
        raise OSError("network down")

    monkeypatch.setattr(scope, "_github_api", fail)
    assert scope.review_covers(tmp_path) is False


def test_review_covers_rejects_gate_status_without_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(monkeypatch, reviews=[])
    assert scope.review_covers(tmp_path) is False


def test_review_covers_rejects_failure_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(monkeypatch, reviews=[_verdict_review(state="failure")])
    assert scope.review_covers(tmp_path) is False


def test_review_covers_rejects_verdict_for_other_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(monkeypatch, reviews=[_verdict_review(commit="b" * 40, head="b" * 40)])
    assert scope.review_covers(tmp_path) is False


def test_review_covers_rejects_non_oracle_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(monkeypatch, reviews=[_verdict_review(login="attacker")])
    assert scope.review_covers(tmp_path) is False


def test_review_covers_prefers_latest_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _review_env(tmp_path, monkeypatch)
    _fake_api(
        monkeypatch,
        reviews=[
            _verdict_review(state="success", submitted="2026-10-14T00:00:01Z"),
            _verdict_review(state="failure", submitted="2026-10-14T00:00:02Z"),
        ],
    )
    assert scope.review_covers(tmp_path) is False


def _bound_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_head: str | None = None) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_run(repo, "init", "-q")
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    git_run(repo, "add", "f.txt")
    git_run(repo, "commit", "-qm", "head")
    head = git_run(repo, "rev-parse", "HEAD")
    reviewed = event_head or head
    _review_event(tmp_path, reviewed)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    _fake_api(monkeypatch, reviews=[_verdict_review(head=reviewed)])
    return repo, head


def test_review_covers_when_checkout_is_reviewed_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    repo, _ = _bound_checkout(tmp_path, monkeypatch)
    assert scope.review_covers(repo) is True


def test_review_covers_rejects_stale_event_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    repo, _ = _bound_checkout(tmp_path, monkeypatch, event_head="b" * 40)
    assert scope.review_covers(repo) is False


def test_review_covers_rejects_new_commit_after_reviewed_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    repo, _ = _bound_checkout(tmp_path, monkeypatch)
    (repo / "f.txt").write_text("two\n", encoding="utf-8")
    git_run(repo, "commit", "-qam", "unreviewed")
    assert scope.review_covers(repo) is False


@pytest.mark.parametrize("area", ["worktree", "index"])
def test_review_covers_rejects_modified_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, area: str) -> None:
    import check_comment_cleanup_scope as scope

    repo, _ = _bound_checkout(tmp_path, monkeypatch)
    (repo / "f.txt").write_text("two\n", encoding="utf-8")
    if area == "index":
        git_run(repo, "add", "f.txt")
        (repo / "f.txt").write_text("one\n", encoding="utf-8")
    assert scope.review_covers(repo) is False


def _merge_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: bool, event_head: str | None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_run(repo, "init", "-q", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git_run(repo, "add", "base.txt")
    git_run(repo, "commit", "-qm", "base")
    git_run(repo, "checkout", "-qb", "topic")
    (repo / "topic.txt").write_text("topic\n", encoding="utf-8")
    git_run(repo, "add", "topic.txt")
    git_run(repo, "commit", "-qm", "topic")
    topic = git_run(repo, "rev-parse", "HEAD")
    git_run(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    git_run(repo, "add", "main.txt")
    git_run(repo, "commit", "-qm", "main")
    git_run(repo, "merge", "-q", "--no-ff", "--no-commit", topic)
    if tamper:
        (repo / "extra.txt").write_text("unreviewed\n", encoding="utf-8")
        git_run(repo, "add", "extra.txt")
    git_run(repo, "commit", "-qm", "merge")
    reviewed = event_head or topic
    _review_event(tmp_path, reviewed)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    _fake_api(monkeypatch, reviews=[_verdict_review(head=reviewed)])
    return repo


def test_review_covers_merge_checkout_of_reviewed_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    repo = _merge_checkout(tmp_path, monkeypatch, tamper=False, event_head=None)
    assert scope.review_covers(repo) is True


def test_review_covers_rejects_merge_checkout_of_other_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    repo = _merge_checkout(tmp_path, monkeypatch, tamper=False, event_head="c" * 40)
    assert scope.review_covers(repo) is False


def test_review_covers_rejects_merge_with_content_outside_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import check_comment_cleanup_scope as scope

    repo = _merge_checkout(tmp_path, monkeypatch, tamper=True, event_head=None)
    assert scope.review_covers(repo) is False


def test_review_covers_rejects_non_repository_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    _bound_checkout(tmp_path, monkeypatch)
    assert scope.review_covers(tmp_path / "missing") is False


@pytest.mark.parametrize("prefix", [["python3"], ["env", "python3"], ["uv", "run", "python3"]])
def test_sys_executable_inline_source_is_not_literal_program_name(prefix: list[str]) -> None:
    prefix_expression = ", ".join(repr(word) for word in prefix)
    source = f'import subprocess, sys\nsubprocess.run([{prefix_expression}, "-c", sys.executable])'
    assert [finding.kind for finding in python_findings("a.py", source)] == ["payload-error"]


def test_sys_executable_in_wrapped_command_position_is_scanned() -> None:
    source = 'import subprocess, sys\nsubprocess.run(["uv", "run", sys.executable, "-c", "# explanation"])'
    assert [finding.text for finding in python_findings("a.py", source)] == ["# explanation"]


@pytest.mark.parametrize("prefix", [["uv", "run"], ["env", "--"]])
def test_wrapped_non_interpreter_dynamic_arguments_are_data(prefix: list[str]) -> None:
    prefix_expression = ", ".join(repr(word) for word in prefix)
    source = f'import subprocess\nsubprocess.run([{prefix_expression}, "pytest", "-k", test_filter])'
    assert not python_findings("a.py", source)


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess\nsubprocess.run(["uv", command, "python3", "-c", source])',
        'import subprocess\nsubprocess.run(["uv", "run", "--with", package, "python3", "-c", source])',
    ],
)
def test_dynamic_wrapper_execution_prefix_fails_visibly(source: str) -> None:
    assert [finding.kind for finding in python_findings("a.py", source)] == ["payload-error"]


OWNERSHIP_LEGACY_EXTERNAL = [
    {"path": "benchbox/_binaries/vendor/tools/", "owner": "upstream", "provenance": "a.py"},
    {"path": "catalog/tools/", "owner": "catalog", "provenance": "a.py"},
]


def ownership_policy(exclusions: set[str] | None) -> dict:
    return policy(external=deepcopy(OWNERSHIP_LEGACY_EXTERNAL), ownership_excluded_members=exclusions)


def ownership_repo(
    tmp_path: Path, partial_notice: bool = False, outside_override: str | None = None
) -> tuple[str, dict]:
    git_repo(tmp_path, "value = 1\n")
    directory = tmp_path / "benchbox/_binaries/vendor/tools"
    directory.mkdir(parents=True)
    (directory / "generator").write_bytes(b"\xff\x00upstream binary")
    (directory / "owned.py").write_text("# maintained explanation\n")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(external=OWNERSHIP_LEGACY_EXTERNAL)))
    catalog = tmp_path / "catalog/tools"
    catalog.mkdir(parents=True)
    (catalog / "upstream.py").write_text("# catalog provenance\n")
    notice = b"prefix\nProtected notice\nsuffix\n" if partial_notice else b"Required upstream notice\n"
    (directory / "PATCHES.md").write_bytes(notice)
    ledger = {
        name: []
        for name in (
            "maintained_roots",
            "ownership_rules",
            "external_entries",
            "format_classes",
            "payloads",
            "derived_rules",
            "consumer_edges",
            "directives",
            "notices",
            "obligations",
            "review_dispositions",
        )
    }
    ledger["version"] = 1
    ledger["maintained_roots"] = [{"id": "repository", "selector": {"prefix": ""}, "kind": "source"}]
    ledger["ownership_rules"] = [
        {
            "id": "owned",
            "owner": "comment-cleanup-owned",
            "state": "ready",
            "priority": 10,
            "blocking_disposition": "Maintained source.",
            "selectors": [{"path": "benchbox/_binaries/vendor/tools/owned.py"}],
        }
    ]
    ledger["external_entries"] = [
        {
            "selector": {"prefix": "benchbox/_binaries/vendor/"},
            "owner": "comment-cleanup-vendor",
            "provenance": "Upstream fixture",
            "governing_requirement": "Approved upstream ownership.",
            "blocking_disposition": "Excluded upstream source.",
        }
    ]
    ledger["ownership_rules"].append(
        {
            "id": "external-ownership-mirrors",
            "owner": "comment-cleanup-external-ownership",
            "state": "blocked",
            "priority": 10,
            "blocking_disposition": "Frozen catalog audit role.",
            "selectors": [{"prefix": "catalog/tools/"}],
        }
    )
    if outside_override == "owned":
        ledger["ownership_rules"].append(
            {
                "id": "catalog-owned",
                "owner": "comment-cleanup-owned",
                "state": "ready",
                "priority": 20,
                "blocking_disposition": "Maintained first-party source.",
                "selectors": [{"path": "catalog/tools/upstream.py"}],
            }
        )
    elif outside_override == "derived":
        package = tmp_path / "benchbox/core/example.py"
        package.parent.mkdir(parents=True)
        package.write_text("value = 1\n")
        (catalog / "upstream.py").write_text("from benchbox.core import example\n# maintained explanation\n")
        ledger["ownership_rules"].append(
            {
                "id": "package-owned",
                "owner": "comment-cleanup-owned",
                "state": "ready",
                "priority": 20,
                "blocking_disposition": "Maintained package.",
                "selectors": [{"path": "benchbox/core/example.py"}],
            }
        )
        ledger["derived_rules"] = [
            {
                "id": "catalog-derived",
                "method": "python-imports",
                "state": "ready",
                "priority": 30,
                "blocking_disposition": "Owned by imported package.",
                "selectors": [{"path": "catalog/tools/upstream.py"}],
            }
        ]
    digest = hashlib.sha256(notice).hexdigest()
    start = len(b"prefix\n") if partial_notice else 0
    end = start + len(b"Protected notice\n") if partial_notice else len(notice)
    ledger["notices"] = [
        {
            "path": "benchbox/_binaries/vendor/tools/PATCHES.md",
            "blob_sha256": digest,
            "byte_start": start,
            "byte_end": end,
            "retained_sha256": hashlib.sha256(notice[start:end]).hexdigest(),
            "governing_requirement": "Retain exact notice.",
            "source_identity": "fixture",
            "owner": "comment-cleanup-vendor",
            "blocking_disposition": "Preserve bytes.",
        }
    ]
    if outside_override == "notice":
        raw = (catalog / "upstream.py").read_bytes()
        outside_notice = deepcopy(ledger["notices"][0])
        outside_notice.update(
            {
                "path": "catalog/tools/upstream.py",
                "blob_sha256": hashlib.sha256(raw).hexdigest(),
                "byte_start": 0,
                "byte_end": len(raw),
                "retained_sha256": hashlib.sha256(raw).hexdigest(),
                "owner": "comment-cleanup-external-ownership",
            }
        )
        ledger["notices"].append(outside_notice)
    (tmp_path / "quality/comment-cleanup-scope.json").write_text(json.dumps(ledger))
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "add",
            "benchbox/",
            "catalog/tools",
            "quality/comment-policy.json",
            "quality/comment-cleanup-scope.json",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "ownership fixture",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(tmp_path), "update-ref", "refs/remotes/origin/develop", "HEAD"], check=True)
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    return base, ledger


def test_immutable_ownership_excludes_approved_binary(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    path = "benchbox/_binaries/vendor/tools/generator"
    assert path in exclusions
    registered = ownership_policy(exclusions)
    assert scan_sources(ROOT, {path: b"\xff\x00upstream binary"}, registered) == []
    assert [f.kind for f in scan_sources(ROOT, {path: b"\xff\x00upstream binary"}, policy())] == ["coverage-error"]


def test_immutable_ownership_scans_new_vendor_member(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    path = "benchbox/_binaries/vendor/tools/new.py"
    (tmp_path / path).write_text("# explanation\n")
    registered = ownership_policy(check_comment_policy.ownership_exclusions(tmp_path, base, False))
    assert [(f.path, f.text) for f in scan_sources(ROOT, {path: b"# explanation\n"}, registered)] == [
        (path, "# explanation")
    ]


def test_candidate_ownership_expansion_is_ineffective(tmp_path: Path) -> None:
    base, ledger = ownership_repo(tmp_path)
    candidate = deepcopy(ledger)
    candidate["external_entries"][0]["selector"] = {"prefix": "benchbox/"}
    candidate["ownership_rules"] = []
    (tmp_path / "quality/comment-cleanup-scope.json").write_text(json.dumps(candidate))
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    path = "benchbox/core/new.py"
    assert path not in exclusions
    assert "benchbox/_binaries/vendor/tools/owned.py" not in exclusions
    assert [f.text for f in scan_sources(ROOT, {path: b"# explanation\n"}, ownership_policy(exclusions))] == [
        "# explanation"
    ]


@pytest.mark.parametrize("changed", [b"Modified upstream notice\n", b"Required upstream notice\nadded text\n"])
def test_immutable_ownership_rejects_changed_notice(tmp_path: Path, changed: bytes) -> None:
    base, _ = ownership_repo(tmp_path)
    (tmp_path / "benchbox/_binaries/vendor/tools/PATCHES.md").write_bytes(changed)
    with pytest.raises(ValueError, match="protected external notice|does not match the head"):
        check_comment_policy.ownership_exclusions(tmp_path, base, False)


def test_immutable_ownership_respects_explicit_owned_override(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    path = "benchbox/_binaries/vendor/tools/owned.py"
    assert path not in exclusions
    assert scan_sources(ROOT, {path: b"# maintained explanation\n"}, policy(external=OWNERSHIP_LEGACY_EXTERNAL)) == []
    assert [
        f.text for f in scan_sources(ROOT, {path: b"# maintained explanation\n"}, ownership_policy(exclusions))
    ] == ["# maintained explanation"]


def test_transition_cannot_select_different_ownership_base(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base, "--ownership-base", "a" * 40]) == 2


@pytest.mark.parametrize("mode", ["strict", "report"])
def test_ownership_mode_scans_new_legacy_prefix_member(tmp_path: Path, mode: str) -> None:
    base, _ = ownership_repo(tmp_path)
    path = "benchbox/_binaries/vendor/tools/new.py"
    (tmp_path / path).write_text("# new explanation\n")
    output = tmp_path / "findings.json"
    status = main(["--root", str(tmp_path), "--mode", mode, "--ownership-base", base, "--json-out", str(output)])
    assert status == (1 if mode == "strict" else 0)
    findings = json.loads(output.read_text())["findings"]
    assert any(f["path"] == path and f["text"] == "# new explanation" for f in findings)


def test_ownership_freezes_legacy_members_outside_ledger_domains(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    old = "catalog/tools/upstream.py"
    new = "catalog/tools/new.py"
    assert old in exclusions
    assert new not in exclusions
    findings = scan_sources(
        ROOT, {old: b"# catalog provenance\n", new: b"# new explanation\n"}, ownership_policy(exclusions)
    )
    assert [(f.path, f.text) for f in findings] == [(new, "# new explanation")]


@pytest.mark.parametrize("mode", ["strict", "report"])
def test_ownership_mode_ignores_candidate_external_expansion(tmp_path: Path, mode: str) -> None:
    base, _ = ownership_repo(tmp_path)
    path = "a.py"
    (tmp_path / path).write_text("# first-party explanation\n")
    candidate = policy(external=[*OWNERSHIP_LEGACY_EXTERNAL, {"path": path, "owner": "fake", "provenance": path}])
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(candidate))
    output = tmp_path / "findings.json"
    status = main(["--root", str(tmp_path), "--mode", mode, "--ownership-base", base, "--json-out", str(output)])
    assert status == (1 if mode == "strict" else 0)
    findings = json.loads(output.read_text())["findings"]
    assert any(f["path"] == path and f["text"] == "# first-party explanation" for f in findings)


def test_ownership_staged_changed_notice_rejects_clean_worktree(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    path = "benchbox/_binaries/vendor/tools/PATCHES.md"
    (tmp_path / path).write_bytes(b"Modified upstream notice\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", path], check=True)
    (tmp_path / path).write_bytes(b"Required upstream notice\n")
    with pytest.raises(ValueError, match="protected external notice|does not match the head"):
        check_comment_policy.ownership_exclusions(tmp_path, base, True)
    assert path in check_comment_policy.ownership_exclusions(tmp_path, base, False)


def test_ownership_staged_clean_notice_ignores_changed_worktree(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path)
    path = "benchbox/_binaries/vendor/tools/PATCHES.md"
    (tmp_path / path).write_bytes(b"Modified upstream notice\n")
    assert path in check_comment_policy.ownership_exclusions(tmp_path, base, True)
    with pytest.raises(ValueError, match="protected external notice|does not match the head"):
        check_comment_policy.ownership_exclusions(tmp_path, base, False)


def test_ownership_partial_notice_allows_outside_edit_without_file_waiver(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path, partial_notice=True)
    path = "benchbox/_binaries/vendor/tools/PATCHES.md"
    raw = b"prefix\nProtected notice\nchanged suffix\n\n```python\n# outside explanation\n```\n"
    (tmp_path / path).write_bytes(raw)
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    assert path not in exclusions
    assert [f.text for f in scan_sources(ROOT, {path: raw}, ownership_policy(exclusions))] == ["# outside explanation"]


def test_ownership_partial_notice_rejects_inside_edit(tmp_path: Path) -> None:
    base, _ = ownership_repo(tmp_path, partial_notice=True)
    (tmp_path / "benchbox/_binaries/vendor/tools/PATCHES.md").write_bytes(b"prefix\nModified notice!\nsuffix\n")
    with pytest.raises(ValueError, match="protected external notice|does not match the head"):
        check_comment_policy.ownership_exclusions(tmp_path, base, False)


NOTICE_PATH = "benchbox/_binaries/vendor/tools/PATCHES.md"


def recomputed_candidate(ledger: dict, raw: bytes, start: int, end: int) -> dict:
    entry = deepcopy(ledger["notices"][0])
    entry.update(
        {
            "byte_start": start,
            "byte_end": end,
            "retained_sha256": hashlib.sha256(raw[start:end]).hexdigest(),
            "blob_sha256": hashlib.sha256(raw).hexdigest(),
        }
    )
    return entry


def write_head_notices(root: Path, ledger: dict, notices: list[dict]) -> None:
    (root / "quality/comment-cleanup-scope.json").write_text(json.dumps({**ledger, "notices": notices}))


@pytest.mark.parametrize("layer", ["scope-range-check", "base-anchored-pins"])
def test_candidate_whole_file_notice_rewrite_with_recomputed_pins_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    import check_comment_cleanup_scope as scope

    base, ledger = ownership_repo(tmp_path)
    raw = b"Modified upstream notice\n"
    (tmp_path / NOTICE_PATH).write_bytes(raw)
    candidate = recomputed_candidate(ledger, raw, 0, len(raw))
    write_head_notices(tmp_path, ledger, [candidate])
    if layer == "base-anchored-pins":
        monkeypatch.setattr(scope, "_check_candidate_ranges", lambda *args: None)
    with pytest.raises(ValueError, match="notice|retained bytes differ|base blob"):
        check_comment_policy.ownership_exclusions(tmp_path, base, False, [candidate])


@pytest.mark.parametrize("layer", ["scope-range-check", "base-anchored-pins"])
def test_candidate_partial_notice_in_range_substitution_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    import check_comment_cleanup_scope as scope

    base, ledger = ownership_repo(tmp_path, partial_notice=True)
    original = (tmp_path / NOTICE_PATH).read_bytes()
    start, end = ledger["notices"][0]["byte_start"], ledger["notices"][0]["byte_end"]
    raw = original[:start] + b"X" * (end - start) + original[end:]
    (tmp_path / NOTICE_PATH).write_bytes(raw)
    candidate = recomputed_candidate(ledger, raw, start, end)
    write_head_notices(tmp_path, ledger, [candidate])
    if layer == "base-anchored-pins":
        monkeypatch.setattr(scope, "_check_candidate_ranges", lambda *args: None)
    with pytest.raises(ValueError, match="protected external notice|retained bytes differ"):
        check_comment_policy.ownership_exclusions(tmp_path, base, False, [candidate])


def test_candidate_whole_file_truncation_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import check_comment_cleanup_scope as scope

    base, ledger = ownership_repo(tmp_path)
    raw = (tmp_path / NOTICE_PATH).read_bytes()[:-1]
    (tmp_path / NOTICE_PATH).write_bytes(raw)
    candidate = recomputed_candidate(ledger, raw, 0, len(raw))
    write_head_notices(tmp_path, ledger, [candidate])
    with pytest.raises(ValueError, match="base blob"):
        check_comment_policy.ownership_exclusions(tmp_path, base, False, [candidate])
    monkeypatch.setattr(scope, "_check_candidate_ranges", lambda *args: None)
    assert NOTICE_PATH not in check_comment_policy.ownership_exclusions(tmp_path, base, False, [candidate])


def test_candidate_unchanged_whole_file_notice_is_still_excluded(tmp_path: Path) -> None:
    base, ledger = ownership_repo(tmp_path)
    raw = (tmp_path / NOTICE_PATH).read_bytes()
    candidate = recomputed_candidate(ledger, raw, 0, len(raw))
    assert NOTICE_PATH in check_comment_policy.ownership_exclusions(tmp_path, base, False, [candidate])


def test_candidate_narrowed_partial_notice_allows_outside_edit(tmp_path: Path) -> None:
    base, ledger = ownership_repo(tmp_path, partial_notice=True)
    raw = (tmp_path / NOTICE_PATH).read_bytes()
    start, end = ledger["notices"][0]["byte_start"], ledger["notices"][0]["byte_end"]
    edited = raw + b"outside edit\n"
    (tmp_path / NOTICE_PATH).write_bytes(edited)
    candidate = recomputed_candidate(ledger, edited, start + 1, end - 1)
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False, [candidate])
    assert NOTICE_PATH not in exclusions


MISSING_NOTICE_PATH = "_binaries/tpc-ds/templates/query_templates/EULA.txt"
HEAD_LEDGER_PATH = "quality/comment-cleanup-scope.json"


def write_head_ledger(root: Path, ledger: dict, **changes: object) -> None:
    (root / HEAD_LEDGER_PATH).write_text(json.dumps({**ledger, **changes}))


def stage_head_ledger(root: Path) -> None:
    subprocess.run(["git", "-C", str(root), "add", HEAD_LEDGER_PATH], check=True)


def head_ownership(root: Path, base: str, reviewed: bool, staged: bool = False) -> set[str] | None:
    candidates = check_comment_policy.candidate_scope_notices(root, staged) if reviewed else None
    return check_comment_policy.ownership_exclusions(root, base, staged, candidates)


@pytest.mark.parametrize("reviewed", [False, True], ids=["unreviewed", "reviewed"])
def test_head_policy_notice_for_untracked_path_is_rejected(tmp_path: Path, reviewed: bool) -> None:
    base, ledger = ownership_repo(tmp_path)
    missing = deepcopy(ledger["notices"][0]) | {"path": MISSING_NOTICE_PATH}
    write_head_ledger(tmp_path, ledger, notices=[*ledger["notices"], missing])
    with pytest.raises(ValueError, match=re.escape(MISSING_NOTICE_PATH)):
        head_ownership(tmp_path, base, reviewed)


@pytest.mark.parametrize("reviewed", [False, True], ids=["unreviewed", "reviewed"])
@pytest.mark.parametrize("field", ["blob_sha256", "retained_sha256"])
def test_head_policy_notice_digest_must_match_head_bytes(tmp_path: Path, reviewed: bool, field: str) -> None:
    base, ledger = ownership_repo(tmp_path)
    stale = deepcopy(ledger["notices"][0]) | {field: "0" * 64}
    write_head_ledger(tmp_path, ledger, notices=[stale])
    with pytest.raises(ValueError, match="digest does not match the head"):
        head_ownership(tmp_path, base, reviewed)


@pytest.mark.parametrize("reviewed", [False, True], ids=["unreviewed", "reviewed"])
def test_head_policy_external_selector_must_match_a_head_path(tmp_path: Path, reviewed: bool) -> None:
    base, ledger = ownership_repo(tmp_path)
    dangling = deepcopy(ledger["external_entries"][0]) | {"selector": {"prefix": "nowhere/"}}
    write_head_ledger(tmp_path, ledger, external_entries=[*ledger["external_entries"], dangling])
    with pytest.raises(ValueError, match="matches no tracked path at the head"):
        head_ownership(tmp_path, base, reviewed)


@pytest.mark.parametrize("reviewed", [False, True], ids=["unreviewed", "reviewed"])
def test_staged_head_policy_is_validated_instead_of_the_worktree_copy(tmp_path: Path, reviewed: bool) -> None:
    base, ledger = ownership_repo(tmp_path)
    missing = deepcopy(ledger["notices"][0]) | {"path": MISSING_NOTICE_PATH}
    write_head_ledger(tmp_path, ledger, notices=[*ledger["notices"], missing])
    stage_head_ledger(tmp_path)
    write_head_ledger(tmp_path, ledger)
    with pytest.raises(ValueError, match=re.escape(MISSING_NOTICE_PATH)):
        head_ownership(tmp_path, base, reviewed, staged=True)
    assert head_ownership(tmp_path, base, False) is not None


@pytest.mark.parametrize("reviewed", [False, True], ids=["unreviewed", "reviewed"])
def test_valid_staged_head_policy_passes_when_the_worktree_copy_is_invalid(tmp_path: Path, reviewed: bool) -> None:
    base, ledger = ownership_repo(tmp_path)
    missing = deepcopy(ledger["notices"][0]) | {"path": MISSING_NOTICE_PATH}
    write_head_ledger(tmp_path, ledger, notices=[*ledger["notices"], missing])
    assert head_ownership(tmp_path, base, reviewed, staged=True) is not None


def test_valid_head_notice_for_a_tracked_file_raises_no_validity_error(tmp_path: Path) -> None:
    base, ledger = ownership_repo(tmp_path)
    path = "catalog/tools/upstream.py"
    raw = (tmp_path / path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    extra = deepcopy(ledger["notices"][0]) | {
        "path": path,
        "blob_sha256": digest,
        "byte_start": 0,
        "byte_end": len(raw),
        "retained_sha256": digest,
        "owner": "comment-cleanup-external-ownership",
    }
    write_head_ledger(tmp_path, ledger, notices=[*ledger["notices"], extra])
    assert head_ownership(tmp_path, base, False) is not None
    with pytest.raises(ValueError, match="must update paths already pinned at the base"):
        head_ownership(tmp_path, base, True)


@pytest.mark.parametrize("reviewed", [False, True], ids=["unreviewed", "reviewed"])
def test_head_policy_external_entry_does_not_exempt_first_party_source_in_its_own_change(
    tmp_path: Path, reviewed: bool
) -> None:
    base, ledger = ownership_repo(tmp_path)
    owned = "benchbox/_binaries/vendor/tools/owned.py"
    entry = deepcopy(ledger["external_entries"][0]) | {"selector": {"path": owned}}
    write_head_ledger(tmp_path, ledger, external_entries=[*ledger["external_entries"], entry])
    assert owned not in head_ownership(tmp_path, base, reviewed)


def test_ownership_absent_ledger_preserves_legacy_behavior(tmp_path: Path) -> None:
    base = git_repo(tmp_path, "value = 1\n")
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    assert exclusions is None
    assert (
        scan_sources(ROOT, {"benchbox/_binaries/vendor/tools/new.py": b"# explanation\n"}, ownership_policy(exclusions))
        == []
    )


@pytest.mark.parametrize("override", ["owned", "notice", "derived"])
def test_legacy_outside_domain_obeys_precise_owned_notice_and_derived_priority(tmp_path: Path, override: str) -> None:
    base, _ = ownership_repo(tmp_path, outside_override=override)
    exclusions = check_comment_policy.ownership_exclusions(tmp_path, base, False)
    path = "catalog/tools/upstream.py"
    assert path not in exclusions
    raw = (tmp_path / path).read_bytes()
    assert scan_sources(ROOT, {path: raw}, policy(external=OWNERSHIP_LEGACY_EXTERNAL)) == []
    assert [f.kind for f in scan_sources(ROOT, {path: raw}, ownership_policy(exclusions))] == ["comment"]


@pytest.mark.parametrize(
    "source, expected",
    [
        (
            'import subprocess, sys\nfrom pathlib import Path\nroot = Path(__file__).resolve().parents[2]\nsubprocess.run([sys.executable, str(root / "scripts" / "validate.py"), *values])',
            [],
        ),
        (
            'import subprocess\nfrom pathlib import Path\nproject = Path(__file__).resolve().parent / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), "--locked", "--", "tool", value])',
            [],
        ),
        (
            'import subprocess\nfrom pathlib import Path\nproject = Path(__file__).resolve().parent / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), "python3", "-c", "# retained"])',
            ["# retained"],
        ),
    ],
)
def test_path_backed_command_operands_preserve_argument_roles(source: str, expected: list[str]) -> None:
    assert [finding.text for finding in python_findings("a.py", source)] == expected


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess, sys\nsubprocess.run([sys.executable, script, *values])",
        'import subprocess\nfrom pathlib import Path\nproject = unknown / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), "tool"])',
        'import subprocess\nfrom pathlib import Path\nstr = converter\nproject = Path(__file__) / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), "tool"])',
        'import subprocess\nfrom pathlib import Path\nPath = constructor\nproject = Path(__file__) / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), "tool"])',
        'import subprocess\nfrom pathlib import Path\nproject = Path(__file__) / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), *command])',
        'import subprocess\nfrom pathlib import Path\nsource = str(Path(__file__) / "source.py")\nsubprocess.run(["python3", "-c", source])',
        'import subprocess\nfrom pathlib import Path\nsource = str(Path(__file__) / "source.py")\nsubprocess.run(["env", "-S", "python3 -c", source])',
        'import subprocess\nfrom pathlib import Path\nproject = Path(__file__) / "scripts"\nsubprocess.run(["uv", "run", "--project", str(project), "python3", "-c", code])',
        'import subprocess\nsubprocess.run(["uv", "run", "--with", package, "python3", "-c", code])',
        'import subprocess\nfrom textwrap import dedent\nsource = dedent(f"print(\\"{value}\\")")\nsubprocess.run(["python3", "-c", source])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("") / "-c"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["uv", "run", "--project", str(Path("") / "-c"), "python3", "-c", code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["uv", "run", str(Path("") / "-c"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["env", "-S", "python3", str(Path("") / "-c"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("") / "./-c"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("") / ".\\\\-c"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("-c") / "foo"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("") / "-c/foo"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("") / "-c\\\\foo"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path(root) / "script.py"), code])',
        'import subprocess\nfrom pathlib import Path\nsubprocess.run(["python3", str(Path("\\\\").parent / "-cprint(1)" / "x# hidden")])',
    ],
)
def test_unproven_command_paths_and_dynamic_source_fail_visibly(source: str) -> None:
    assert [finding.kind for finding in python_findings("a.py", source)] == ["payload-error"]


@pytest.mark.parametrize(
    "imports, executable",
    [
        ("import sys\nimport sys", "sys.executable"),
        ("import sys as runtime\nimport sys as runtime", "runtime.executable"),
        ("from sys import executable\nfrom sys import executable", "executable"),
    ],
)
def test_identical_import_actors_keep_inline_source_visible(imports: str, executable: str) -> None:
    source = f"import subprocess\n{imports}\nsubprocess.run([{executable}, '-c', '# explanation'])"
    findings = python_findings("a.py", source)
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", "# explanation")]


@pytest.mark.parametrize(
    "binding",
    [
        "sys = opaque",
        "sys = sys",
        "from alternate import sys",
        "import alternate as sys",
    ],
)
def test_assignment_or_differing_import_actor_stays_ambiguous(binding: str) -> None:
    source = (
        f"import subprocess\nimport sys\nimport sys\n{binding}\nsubprocess.run([sys.executable, '-c', '# explanation'])"
    )
    findings = python_findings("a.py", source)
    assert [(finding.kind, finding.text) for finding in findings] == [
        ("payload-error", "unresolved executable source: '# explanation'")
    ]


def test_local_parameter_shadow_stays_ambiguous_with_duplicate_outer_imports() -> None:
    source = "import subprocess\nimport sys\nimport sys\ndef run(sys):\n    subprocess.run([sys.executable, '-c', '# explanation'])\n"
    findings = python_findings("a.py", source)
    assert [(finding.kind, finding.text) for finding in findings] == [
        ("payload-error", "unresolved executable source: '# explanation'")
    ]


@pytest.mark.parametrize(
    "tag, payload, comment",
    [
        ("c", "int value = 1; // explanation", "// explanation"),
        ("powershell", "$value = 1 # explanation", "# explanation"),
    ],
)
def test_document_fences_use_existing_c_and_powershell_adapters(tag: str, payload: str, comment: str) -> None:
    findings = scan("docs/example.md", f"```{tag}\n{payload}\n```\n", "examples")
    assert [(finding.kind, finding.text, finding.line) for finding in findings] == [("comment", comment, 2)]


def test_yaml_multiple_documents_scan_every_executable_scalar() -> None:
    source = "query: SELECT 1 -- first\n---\nquery: SELECT 2 -- second\n"
    findings = scan("config.yaml", source, "yaml")
    assert [(finding.kind, finding.text, finding.line) for finding in findings] == [
        ("comment", "-- first", 1),
        ("comment", "-- second", 3),
    ]
    assert [finding.symbol for finding in findings] == ["document:0.query:", "document:1.query:"]


@pytest.mark.parametrize("tail", ["query: [invalid", "query: *missing", "cycle: &cycle\n  child: *cycle"])
def test_yaml_later_document_errors_fail_closed(tail: str) -> None:
    findings = scan("config.yaml", f"query: SELECT 1 -- first\n---\n{tail}\n", "yaml")
    assert [finding.kind for finding in findings] == ["coverage-error"]


def test_json_does_not_accept_yaml_multiple_documents() -> None:
    findings = scan("config.json", '{"query": "SELECT 1 -- first"}\n---\n{"query": "SELECT 2 -- second"}\n', "json")
    assert [finding.kind for finding in findings] == ["coverage-error"]


@pytest.fixture
def dependency_artifact_inputs(tmp_path: Path, monkeypatch):
    import io
    import zipfile

    import check_comment_cleanup_scope as scope

    wheel_path = "_project/scripts/vendor/todo_db-0.8.1-py3-none-any.whl"
    project_path = "_project/scripts/pyproject.toml"
    lock_path = "_project/scripts/uv.lock"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("todo_db-0.8.1.dist-info/METADATA", "Name: todo-db\nVersion: 0.8.1\n")
        archive.writestr("todo_db/__init__.py", "value = 1\n")
    wheel = buffer.getvalue()
    project = b'[project]\ndependencies = ["todo-db[mcp]"]\n[tool.uv.sources]\ntodo-db = {path = "vendor/todo_db-0.8.1-py3-none-any.whl"}\n'
    digest = hashlib.sha256(wheel).hexdigest()
    lock = (
        '[[package]]\nname = "todo-db"\nversion = "0.8.1"\n'
        'source = {path = "vendor/todo_db-0.8.1-py3-none-any.whl"}\n'
        'wheels = [{filename = "todo_db-0.8.1-py3-none-any.whl", hash = "sha256:' + digest + '"}]\n'
    ).encode()
    frozen = {wheel_path: wheel, project_path: project, lock_path: lock}
    index = deepcopy(frozen)
    for path, raw in frozen.items():
        destination = tmp_path / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
    monkeypatch.setattr(scope, "base_blob", lambda root, base, path: frozen[path])
    monkeypatch.setattr(scope, "git", lambda root, *args: index[args[-1].removeprefix(":")])
    records = [{"path": wheel_path, "owner": "comment-cleanup-project-tooling", "rule": "tooling", "state": "blocked"}]
    rules = [{"id": "tooling", "selectors": [{"prefix": "_project/scripts/"}]}]
    external = [{"path": wheel_path, "owner": "todo-db", "provenance": project_path}]
    return scope, wheel_path, project_path, lock_path, frozen, index, records, rules, external


def test_verify_upstream_release_validates_real_github_asset(tmp_path: Path) -> None:
    from check_comment_cleanup_scope import _verify_upstream_release

    digest = "3a878a3ac2e7c3b458ed3e71d53d036456ba017eb9ec1adfa030d823cf2c2ffd"
    release = tmp_path / "releases/download/v0.10.1"
    release.mkdir(parents=True)
    (release / "SHA256SUMS").write_text(f"{digest}  todo_db-0.10.1-py3-none-any.whl\n", encoding="utf-8")
    repo_url = tmp_path.as_uri()

    _verify_upstream_release(repo_url, "0.10.1", "todo_db-0.10.1-py3-none-any.whl", digest)
    with pytest.raises(ValueError, match="wheel hash mismatch"):
        _verify_upstream_release(repo_url, "0.10.1", "todo_db-0.10.1-py3-none-any.whl", "0" * 64)
    with pytest.raises(ValueError, match="does not contain"):
        _verify_upstream_release(repo_url, "0.10.1", "other-0.10.1-py3-none-any.whl", digest)


def test_pep440_version_ordering() -> None:
    from check_comment_cleanup_scope import _parse_version

    assert _parse_version("0.9.0rc1") < _parse_version("0.9.0")
    assert _parse_version("0.9.0a1") < _parse_version("0.9.0b1") < _parse_version("0.9.0rc1")
    assert _parse_version("0.9.0.dev1") < _parse_version("0.9.0")
    assert _parse_version("1!0.9.0") > _parse_version("0.10.0")
    assert _parse_version("0.9.0") < _parse_version("0.9.0.post1")


def test_declares_evaluates_pep508_specifiers_fail_closed() -> None:
    from check_comment_cleanup_scope import _declares

    assert _declares("todo-db[mcp]", "todo-db", "0.10.1")
    assert _declares("todo-db>=0.9.0", "todo-db", "0.10.1")
    assert not _declares("todo-db>=0.11.0", "todo-db", "0.10.1")
    assert _declares("todo-db===0.10.1", "todo-db", "0.10.1")
    assert not _declares("todo-db===0.8.1", "todo-db", "0.10.1")
    assert not _declares("todo-db???invalid", "todo-db", "0.10.1")
    assert _declares("todo-db~=2", "todo-db", "2.5")
    assert not _declares("todo-db~=2", "todo-db", "3.0")
    assert _declares("todo-db~=2.2", "todo-db", "2.5")
    assert not _declares("todo-db~=2.2", "todo-db", "3.0")
    assert _declares("todo-db~=2.2.0", "todo-db", "2.2.5")
    assert not _declares("todo-db~=2.2.0", "todo-db", "2.3.0")
    assert _declares("todo-db==0.10.*", "todo-db", "0.10.1")
    assert not _declares("todo-db==0.9.*", "todo-db", "0.10.1")


def test_trusted_locked_dependency_overrides_only_generic_prefix(tmp_path: Path, dependency_artifact_inputs) -> None:
    scope, path, _, _, _, _, records, rules, external = dependency_artifact_inputs
    assert scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external) == {path}
    assert records[0]["state"] == "excluded"


@pytest.mark.parametrize("guard", ["exact-owned", "derived", "notice", "candidate-only", "legacy-prefix", "hash"])
def test_dependency_classification_preserves_ownership_guards(
    tmp_path: Path, dependency_artifact_inputs, guard: str
) -> None:
    scope, path, _, lock_path, frozen, _, records, rules, external = dependency_artifact_inputs
    if guard == "exact-owned":
        rules[0]["selectors"] = [{"path": path}]
    elif guard in {"derived", "notice"}:
        records[0]["rule"] = guard
    elif guard == "candidate-only":
        external.clear()
    elif guard == "legacy-prefix":
        external[0]["path"] = "_project/scripts/vendor/"
    elif guard == "hash":
        frozen[lock_path] = frozen[lock_path].replace(hashlib.sha256(frozen[path]).hexdigest().encode(), b"0" * 64)
    assert scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external) == set()
    assert records[0]["state"] == "blocked"


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("changed", ["artifact", "dependency", "lock"])
def test_dependency_replacements_fail_closed(
    tmp_path: Path, dependency_artifact_inputs, staged: bool, changed: str
) -> None:
    scope, path, project_path, lock_path, frozen, index, records, rules, external = dependency_artifact_inputs
    changed_path = {"artifact": path, "dependency": project_path, "lock": lock_path}[changed]
    raw = frozen[changed_path]
    if changed == "artifact":
        raw += b"replacement"
    elif changed == "dependency":
        raw = raw.replace(b'"todo-db[mcp]"', b'"other-package"')
    else:
        raw = raw.replace(hashlib.sha256(frozen[path]).hexdigest().encode(), b"0" * 64)
    if staged:
        index[changed_path] = raw
    else:
        (tmp_path / changed_path).write_bytes(raw)
    with pytest.raises(scope.PolicyError, match="immutable dependency (artifact|binding) changed"):
        scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external, staged)


@pytest.mark.parametrize(
    "case",
    [
        "bumped",
        "downgrade",
        "still-listed",
        "no-replacement",
        "replacement-missing",
        "replacement-unbound",
        "replacement-mismatched-lock",
        "replacement-invalid-metadata",
        "missing-rollout-evidence",
    ],
)
def test_dependency_removed_only_by_a_verified_policy_wheel_bump(
    tmp_path: Path, dependency_artifact_inputs, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import io
    import zipfile

    scope, path, project_path, lock_path, frozen, _, records, rules, external = dependency_artifact_inputs
    monkeypatch.setattr(scope, "_verify_upstream_release", lambda *a, **k: None)
    (tmp_path / path).unlink()

    base_policy_bytes = json.dumps({"version": 1, "external": external, "exceptions": []}).encode()
    frozen["quality/comment-policy.json"] = base_policy_bytes
    frozen["quality/comment-policy-approved-external.json"] = b'{"version": 1, "paths": []}'
    frozen["_project/analysis/batch-rollout-evidence.json"] = json.dumps(
        {"source": {"repository": "https://github.com/joeharris76/todo-db"}}
    ).encode()

    bump_version = "0.9.0" if case != "downgrade" else "0.8.0"
    replacement = {**external[0], "path": path.replace("0.8.1", bump_version)}
    head_external = {
        "bumped": [replacement],
        "downgrade": [replacement],
        "still-listed": [external[0], replacement],
        "no-replacement": [],
        "replacement-missing": [replacement],
        "replacement-unbound": [replacement],
        "replacement-mismatched-lock": [replacement],
        "replacement-invalid-metadata": [replacement],
        "missing-rollout-evidence": [replacement],
    }[case]

    meta_version = bump_version if case != "replacement-invalid-metadata" else "0.8.1"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as arc:
        arc.writestr(f"todo_db-{bump_version}.dist-info/METADATA", f"Name: todo-db\nVersion: {meta_version}\n")
        arc.writestr("todo_db/__init__.py", "value = 2\n")
    new_wheel = buf.getvalue()

    if case != "replacement-missing":
        (tmp_path / replacement["path"]).write_bytes(new_wheel)

    bound_version = bump_version if case != "replacement-unbound" else "0.8.1"
    new_project = (
        f'[project]\ndependencies = ["todo-db[mcp]"]\n'
        f'[tool.uv.sources]\ntodo-db = {{path = "vendor/todo_db-{bound_version}-py3-none-any.whl"}}\n'
    ).encode()
    (tmp_path / project_path).write_bytes(new_project)

    digest = "sha256:" + (hashlib.sha256(new_wheel).hexdigest() if case != "replacement-mismatched-lock" else "0" * 64)
    new_lock = (
        f'[[package]]\nname = "todo-db"\nversion = "{bump_version}"\n'
        f'source = {{path = "vendor/todo_db-{bump_version}-py3-none-any.whl"}}\n'
        f'wheels = [{{filename = "todo_db-{bump_version}-py3-none-any.whl", hash = "{digest}"}}]\n'
    ).encode()
    (tmp_path / lock_path).write_bytes(new_lock)

    policy_file = tmp_path / "quality/comment-policy.json"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    policy_file.write_text(json.dumps({"version": 1, "external": head_external, "exceptions": []}), encoding="utf-8")

    if case != "missing-rollout-evidence":
        evidence_file = tmp_path / "_project/analysis/batch-rollout-evidence.json"
        evidence_file.parent.mkdir(parents=True, exist_ok=True)
        raw_hash = hashlib.sha256(new_wheel).hexdigest()
        evidence_data = {
            "artifact": {
                "filename": PurePosixPath(replacement["path"]).name,
                "sha256": raw_hash,
                "origin": "GitHub release asset",
                "build": {
                    "source_input": f"git archive v{bump_version} (0123456789012345678901234567890123456789)",
                    "reproducibility": {"matching_sha256": raw_hash},
                },
            }
        }
        evidence_file.write_text(json.dumps(evidence_data), encoding="utf-8")

    if case == "bumped":
        assert scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external) == set()
    else:
        with pytest.raises(scope.PolicyError, match="immutable dependency artifact removed"):
            scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external)


@pytest.mark.parametrize("staged", [False, True])
def test_dependency_protection_reads_selected_tree(tmp_path: Path, dependency_artifact_inputs, staged: bool) -> None:
    scope, path, _, _, frozen, index, records, rules, external = dependency_artifact_inputs
    if staged:
        (tmp_path / path).write_bytes(frozen[path] + b"unstaged replacement")
    else:
        index[path] += b"staged replacement"
    assert scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external, staged) == {path}


@pytest.mark.parametrize("changed", [False, True])
def test_preclassified_external_dependency_still_checks_immutable_bytes(
    tmp_path: Path, dependency_artifact_inputs, changed: bool
) -> None:
    scope, path, _, _, frozen, _, records, rules, external = dependency_artifact_inputs
    records[0].update(rule="external", state="excluded")
    if changed:
        (tmp_path / path).write_bytes(frozen[path] + b"replacement")
        with pytest.raises(scope.PolicyError, match="immutable dependency artifact changed"):
            scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external)
    else:
        assert scope.immutable_dependency_artifacts(tmp_path, "base", records, rules, external) == {path}


@pytest.mark.parametrize(
    "name,source,language,expected",
    [
        (
            "dbt",
            "{{ config(materialized='incremental') }}\nSELECT * FROM {{ ref('orders') }} -- explanation",
            "sql+jinja",
            "comment",
        ),
        ("literal", "{{ '-- hidden prose' }}", "sql+jinja", "comment"),
        ("binding", '{% set sql="SELECT 1 -- hidden" %}{{ sql }}', "sql+jinja", "comment"),
        ("quoted", "SELECT '{{ '-- data' }}'", "sql+jinja", None),
        ("malformed", "SELECT {{ unclosed\n-- hidden", "sql+jinja", "coverage-error"),
        ("unknown", "{{ unknown() }}", "sql+jinja", "coverage-error"),
        ("hook", "{{ config(pre_hook='SELECT 1 -- hidden') }}SELECT 1", "sql+jinja", "coverage-error"),
        ("filter", "{{ '-- hidden' | trim }}", "sql+jinja", "coverage-error"),
        ("forward", '{{ sql }}{% set sql="SELECT 1" %}', "sql+jinja", "coverage-error"),
        ("branchbinding", '{% if x %}{% set sql="SELECT 1" %}{% endif %}{{ sql }}', "sql+jinja", "coverage-error"),
        (
            "branches",
            "SELECT '{% if is_incremental() %}a'{% else %}b' -- user's hidden{% endif %}",
            "sql+jinja",
            "comment",
        ),
        ("htmlinvalid", "<html>{{ broken</html>", "html+jinja", "coverage-error"),
        ("groovy", "sh '''\n# hidden shell prose\necho ok\n'''", "groovy", "comment"),
        ("groovydynamic", "sh command", "groovy", "coverage-error"),
        ("groovygstring", 'sh "echo $SECRET"', "groovy", "coverage-error"),
        ("groovyescape", "sh 'echo \\nvalue'", "groovy", "coverage-error"),
        ("groovycompound", "sh 'echo ok' + command", "groovy", "coverage-error"),
        ("groovyexecute", "'echo ok'.execute()", "groovy", "coverage-error"),
        ("htmloutput", "<script>{{ payload }}</script>", "html+jinja", "coverage-error"),
        ("htmlliteral", '<script>{{ "// hidden" }}</script>', "html+jinja", "coverage-error"),
        ("htmlemittedtags", '{{ "<script>// hidden</script>" }}', "html+jinja", "coverage-error"),
        ("htmlbranch", "{% if x %}<script>// hidden</script>{% endif %}", "html+jinja", "comment"),
        ("htmlstatic", "<div>{# template prose #}</div>", "html+jinja", "comment"),
        ("quotedcallee", 'this."sh"("echo ok # hidden")', "groovy", "coverage-error"),
        ("unclosedcall", "sh('echo ok'", "groovy", "coverage-error"),
        ("closedcall", "sh('echo ok # hidden')", "groovy", "comment"),
        ("namedclosed", "sh(script: 'echo ok # hidden')", "groovy", "comment"),
        ("uniquekeysource", '{{ config(unique_key="id -- hidden") }} SELECT 1', "sql+jinja", "coverage-error"),
        (
            "uniquekeyexpression",
            '{{ config(unique_key="concat(user_id,session_number)") }} SELECT 1',
            "sql+jinja",
            "coverage-error",
        ),
        (
            "materializedunknown",
            '{{ config(materialized="custom -- hidden") }} SELECT 1',
            "sql+jinja",
            "coverage-error",
        ),
        (
            "schemachangeunknown",
            '{{ config(on_schema_change="custom -- hidden") }} SELECT 1',
            "sql+jinja",
            "coverage-error",
        ),
    ],
)
def test_template_and_groovy_carriers_fail_closed(name, source, language, expected):
    findings = scan("case." + language, source, language)
    if expected is None:
        assert findings == [], name
    else:
        assert expected in {finding.kind for finding in findings}, name


def test_groovy_shell_payload_location():
    findings = scan("Jenkinsfile", "sh '''\n# shell prose\necho ok\n'''", "groovy")
    assert [(finding.line, finding.text) for finding in findings if finding.kind == "comment"] == [(2, "# shell prose")]


def test_owned_template_css_comments_are_found_inside_template_logic():
    source = "{% if x %}<style>/* owned CSS */a{color:red}</style>{% endif %}"
    findings = scan("page.html", source, "html+jinja")
    assert not any(finding.kind == "coverage-error" for finding in findings)
    assert any(finding.kind == "comment" and "owned CSS" in finding.text for finding in findings)


ASTRO_SOURCE = """---
// frontmatter explanation
const title = "x";
---
<!-- template explanation -->
<div>{/* expression explanation */}{title}</div>
<style>
  /* style explanation */
  div { color: red; }
</style>
<script>
  // script explanation
  console.log("<!-- data -->");
</script>
"""


def test_astro_template_comments_are_found_without_flagging_embedded_blocks() -> None:
    source = "<div>{/* expression */}</div>\n<!-- html -->\n<style>a::after { content: '<!-- data -->'; }</style>\n"
    findings = scan("a.astro", source, "astro")
    assert [(f.line, f.kind, f.text) for f in findings if f.kind == "comment" and f.text.startswith("<!--")] == [
        (2, "comment", "<!-- html -->")
    ]


ASTRO_STRING_MARKER_SOURCES = [
    '<a title="<!-- data -->">x</a>\n',
    "<a title='<!-- data -->'>x</a>\n",
    '<p>{"<!-- data -->"}</p>\n',
    "<p>{`<!-- ${x} -->`}</p>\n",
    "---\nconst s = '<!-- data -->';\n---\n<p>x</p>\n",
]


def test_astro_html_comment_markers_inside_strings_are_data() -> None:
    for source in ASTRO_STRING_MARKER_SOURCES:
        assert not [f for f in scan("a.astro", source, "astro") if f.text.startswith("<!--")]


@pytest.mark.parametrize(
    "source",
    [
        "<script>{# note #}// hidden</script>",
        "<scr{# note #}ipt>// hidden</script>",
    ],
)
def test_template_comments_cannot_hide_assembled_executable_regions(source):
    findings = scan("page.html", source, "html+jinja")
    assert any(finding.kind == "coverage-error" for finding in findings)


def notebook_cell(source: str, metadata: dict | None = None) -> str:
    return json.dumps(
        {
            "metadata": metadata
            if metadata is not None
            else {"language_info": {"name": "python", "pygments_lexer": "ipython3"}},
            "cells": [{"id": "stable", "cell_type": "code", "source": source.splitlines(keepends=True)}],
        }
    )


def test_ipython_literal_shell_and_python_offsets() -> None:
    assert not scan("a.ipynb", notebook_cell("!pip install -q benchbox duckdb\n"), "notebook")
    findings = scan(
        "a.ipynb", notebook_cell("!echo ok # shell comment\n%matplotlib inline\n# Python comment\n"), "notebook"
    )
    assert [(f.line, f.text, f.symbol) for f in findings if f.kind == "comment"] == [
        (3, "# Python comment", "cell:stable:"),
        (1, "# shell comment", "cell:stable:shell:"),
    ]
    assert any(f.kind == "coverage-error" for f in findings)
    findings = scan("a.ipynb", notebook_cell('!python -c "# nested"\n'), "notebook")
    assert [(f.kind, f.text) for f in findings if f.kind == "comment"] == [("comment", "# nested")]
    assert any(f.kind == "coverage-error" for f in findings)


@pytest.mark.parametrize(
    "source",
    [
        "%run evil.py\n",
        "!cmd /c rem hidden prose\n",
        "!powershell -Command Write-Output\n",
        "%pip uninstall package\n",
        "%%bash\n# hidden\n",
        "value = !echo ok\n",
        "!!echo ok\n",
        "!echo {dangerous()}\n",
        "!echo $name\n",
        "!echo a" + chr(92) + "\nb\n",
        "if True:\n    !echo ok\n",
        "x = (\n!echo ok\n)\n",
        "x = " + chr(92) + "\n!echo ok\n",
        "%matplotlib inline # comment\n",
        '!python -c "$CODE"\n',
    ],
)
def test_unknown_ipython_constructs_remain_coverage_errors(source: str) -> None:
    findings = scan("a.ipynb", notebook_cell(source), "notebook")
    assert any(f.kind == "coverage-error" for f in findings)


def test_notebook_multiline_strings_are_not_magics() -> None:
    source = 'x = """\n!echo literal\n%matplotlib inline\n"""\n# retained\n'
    findings = scan("a.ipynb", notebook_cell(source), "notebook")
    assert [(f.line, f.text) for f in findings] == [(5, "# retained")]


@pytest.mark.parametrize(
    "metadata",
    [
        {"language_info": {"name": "python"}},
        {"language_info": {"name": "python", "codemirror_mode": "python"}},
        {"language_info": []},
    ],
)
def test_notebook_requires_explicit_ipython_metadata(metadata: dict) -> None:
    findings = scan("a.ipynb", notebook_cell("!echo ok\n", metadata), "notebook")
    assert any(f.kind == "coverage-error" for f in findings)


def test_notebook_unknown_cell_does_not_hide_other_cells() -> None:
    source = json.loads(notebook_cell("%run evil.py\n"))
    source["cells"].extend(
        [
            {"id": "python", "cell_type": "code", "source": ["# retained Python\n"]},
            {"id": "shell", "cell_type": "code", "source": ["!echo ok # retained shell\n"]},
        ]
    )
    findings = scan("a.ipynb", json.dumps(source), "notebook")
    assert any(f.kind == "coverage-error" and f.symbol == "cell:stable:" for f in findings)
    assert {f.text for f in findings if f.kind == "comment"} == {"# retained Python", "# retained shell"}


def test_notebook_static_pip_arguments_and_offsets() -> None:
    source = "%pip install benchbox[databricks] matplotlib seaborn pandas --quiet\n# retained\n"
    findings = scan("a.ipynb", notebook_cell(source), "notebook")
    assert [(f.line, f.kind, f.text) for f in findings] == [(2, "comment", "# retained")]


@pytest.mark.parametrize(
    "source",
    [
        "%pip uninstall package\n",
        "%pip install $PACKAGE\n",
        "%pip install {package}\n",
        "%pip install package; python -c pass\n",
        "%pip install package # hidden\n",
        '%pip install "package"\n',
        "%pip install --quiet\n",
        "%pip install -r requirements.txt\n",
        "%pip install --config-settings x=y package\n",
        "%pip install git+https://example.test/package\n",
        "%%pip install package\n",
        "x = (\n%pip install package\n)\n",
        "x = \\\n%pip install package\n",
        "x = %pip install package\n",
        "%pip install demo-1.0-py3-none-any.whl\n",
        "%pip install demo.tar.gz\n",
        "%pip install demo.zip\n",
        "%pip install demo.tar.bz2\n",
        "%pip install demo.tar.xz\n",
        "%pip install demo.tar.lz\n",
        "%pip install demo.tar.lzma\n",
        "%pip install demo.WHL[extra]\n",
        "%pip install demo.ta[r]\n",
        "%pip install .\n",
        "%pip install ../project\n",
        "%pip install -r requirements.txt\n",
        "%pip install https://example.test/demo.whl\n",
        "!pip install demo-1.0-py3-none-any.whl\n",
        "!pip install demo.tar.gz\n",
        "!pip install demo.zip\n",
        "!pip install demo.tar.bz2\n",
        "!pip install demo.tar.xz\n",
        "!pip install demo.tar.lz\n",
        "!pip install demo.tar.lzma\n",
        "!pip install demo.WHL[extra]\n",
        "!pip install demo.ta[r]\n",
        "!pip install .\n",
        "!pip install ../project\n",
        "!pip install -r requirements.txt\n",
        "!pip install https://example.test/demo.whl\n",
        "!pip3 install demo-1.0-py3-none-any.whl\n",
        "!pip3 install demo.tar.gz\n",
        "!pip3 install demo.zip\n",
        "!pip3 install demo.tar.bz2\n",
        "!pip3 install demo.tar.xz\n",
        "!pip3 install demo.tar.lz\n",
        "!pip3 install demo.tar.lzma\n",
        "!pip3 install demo.WHL[extra]\n",
        "!pip3 install demo.ta[r]\n",
        "!pip3 install .\n",
        "!pip3 install ../project\n",
        "!pip3 install -r requirements.txt\n",
        "!pip3 install https://example.test/demo.whl\n",
    ],
)
def test_notebook_pip_source_and_file_options_remain_unknown(source: str) -> None:
    findings = scan("a.ipynb", notebook_cell(source), "notebook")
    assert any(f.kind == "coverage-error" for f in findings)


def test_path_parameter_html_sink_preserves_comment_line() -> None:
    source = 'from pathlib import Path\ndef write(directory: Path):\n    directory = directory.resolve()\n    (directory / "page.html").write_text("""<style>\n/* visible */\n</style>""")\n'
    assert [(f.line, f.text) for f in scan("a.py", source, "python")] == [(5, "/* visible */")]


def test_c_include_targets_are_not_comments() -> None:
    findings = scan("a.c", '#include <stdio.h>\n#include "local.h"\nint x; /* note */\n', "c")
    assert [(f.line, f.text) for f in findings] == [(3, "/* note */")]


@pytest.mark.parametrize(
    ("path", "source", "expected"),
    [
        ("tests/a.jsonl", '{"a": 1}\n\n{"b": [2]}\n', []),
        ("tests/a.xml", "<a><!-- note --><b/></a>\n", [(1, "<!-- note -->")]),
        ("docs/CNAME", "example.org\n", []),
    ],
)
def test_data_formats_have_adapters(path: str, source: str, expected: list) -> None:
    findings = scan(path, source, language(path))
    assert [(f.line, f.text) for f in findings] == expected


def test_invalid_json_line_is_a_coverage_error() -> None:
    findings = scan("tests/a.jsonl", '{"a": 1}\n# not json\n', "jsonl")
    assert [f.kind for f in findings] == ["coverage-error"]


@pytest.mark.parametrize("path", ["tests/parity/fixtures/.gitkeep", "docs/operations/key.pem"])
def test_inert_data_files_are_not_sources(path: str) -> None:
    assert language(path) is None


def test_reviewed_process_argv_is_exact() -> None:
    from comment_execution import REVIEWED_PROCESS_ARGV

    path, argv = next(key for key in REVIEWED_PROCESS_ARGV if key[0] == "benchbox/core/tpch/generator.py")
    source = f"import subprocess\ncmd = {argv}\nsubprocess.run(cmd)\n"
    assert not [f for f in scan(path, source, "python") if f.kind == "payload-error"]
    assert [f.kind for f in scan("other.py", source, "python")] == ["payload-error"]
    edited = source.replace("'-vf'", "'-c'")
    assert [f.kind for f in scan(path, edited, "python")] == ["payload-error"]


def test_reviewed_process_argv_entries_match_current_sources() -> None:
    from comment_execution import REVIEWED_PROCESS_ARGV, PythonBindings

    checked = 0
    for path, argv in REVIEWED_PROCESS_ARGV:
        if not (ROOT / path).exists():
            assert not DEVELOPMENT_TREE and path.startswith("_project/"), (path, argv)
            continue
        checked += 1
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        bindings = PythonBindings(tree)
        assert any(isinstance(node, ast.Call) and bindings.reviewed_argv(path, node) for node in ast.walk(tree)), (
            path,
            argv,
        )
    assert checked


def test_absolute_literal_path_executable_is_resolved() -> None:
    source = "import subprocess\nfrom pathlib import Path\nhelper = Path('/usr/libexec/java_home')\nsubprocess.run([str(helper), '-v', '17'])\n"
    assert scan("a.py", source, "python") == []


def test_module_file_path_script_operand_is_resolved() -> None:
    source = "import subprocess, sys\nfrom pathlib import Path\nscript = Path(__file__).parent / 'run.py'\nsubprocess.run([sys.executable, str(script)])\n"
    assert scan("a.py", source, "python") == []
    rebound = "__file__ = '-c'\n" + source
    assert [f.kind for f in scan("a.py", rebound, "python")] == ["payload-error"]


def test_tailwind_apply_does_not_hide_css_comments() -> None:
    source = ".btn {\n  @apply inline-flex px-4;\n}\n/* note */\n"
    assert [(f.line, f.kind) for f in scan("a.css", source, "css")] == [(4, "comment")]


@pytest.mark.parametrize(
    ("literal", "kinds"),
    [("_binaries/dsdgen", []), ("-c", ["payload-error"])],
)
def test_literal_path_executable_must_not_be_an_option(literal: str, kinds: list) -> None:
    source = f"import subprocess\nfrom pathlib import Path\nexe = Path({literal!r})\nsubprocess.run([str(exe), '-c', 'print(1)'])\n"
    assert [f.kind for f in scan("a.py", source, "python")] == kinds


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ("{% for p in posts %}<li>{{ p.title }}</li>{% endfor %}\n", []),
        ("{% if x %}<!-- note -->{% endif %}\n", ["comment"]),
        ("<script>var a = '{{ name }}';</script>\n", ["coverage-error"]),
        ("{{ '<!-- x -->' }}\n", ["coverage-error"]),
        ('<script data-v="{{ v }}">var a = 1;</script>\n', []),
    ],
)
def test_jinja_html_template_logic_is_bounded(source: str, kinds: list) -> None:
    assert [f.kind for f in scan("a.html", source, "html+jinja")] == kinds


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ('read -r -a parts <<< "$(git rev-list --parents -n 1 HEAD)"\n', []),
        ('if ! jq -e . <<<"$payload" >/dev/null; then\n  exit 1\nfi\n', []),
        ('value=$(jq -r .a <<< "$json")\n', []),
        ('python3 <<< "$code"\n', ["coverage-error"]),
        ('hammerdbcli <<< "$script"\n', ["coverage-error"]),
        ('xargs -n1 <<< "$items"\n', ["coverage-error"]),
    ],
)
def test_here_string_consumers_are_classified(source: str, kinds: list) -> None:
    assert [f.kind for f in scan("a.sh", source, "bash")] == kinds


def test_github_expressions_in_run_scripts_are_data() -> None:
    source = (
        "jobs:\n  a:\n    steps:\n      - run: |\n"
        '          uv run -- python -c "\n'
        "          name = '${{ matrix.comparison }}'\n"
        "          # hidden\n"
        "          print(name)\n"
        '          "\n'
    )
    findings = scan(".github/workflows/a.yml", source, "yaml")
    assert [f.kind for f in findings] == ["comment"]
    assert findings[0].text == "# hidden"


def test_github_expressions_outside_workflows_stay_dynamic() -> None:
    source = "steps:\n  - run: |\n      uv run -- python -c \"print('${{ x }}')\"\n"
    assert [f.kind for f in scan("docs/a.yml", source, "yaml")] == ["coverage-error"]


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ('uv run --with "$wheel" -- python -c "import sys  # note"\n', ["comment"]),
        ('env A="$x" python -c "print(1)  # note"\n', ["comment"]),
        ('uv run --with "$wheel" python -c "print(1)"\n', ["coverage-error"]),
        ('uv run -- python -c "$code"\n', ["coverage-error"]),
    ],
)
def test_wrapper_dynamic_words_before_the_command(source: str, kinds: list) -> None:
    assert sorted(f.kind for f in scan("a.sh", source, "bash")) == kinds


def test_shell_fallback_scans_interpreter_chunks_when_full_parse_fails() -> None:
    source = 'X=$(git show a:b 2>/dev/null \\\n  || echo "{}")\npython3 -c "import sys  # note"\n'
    findings = scan("a.sh", source, "bash")
    assert [(f.kind, f.line, f.text) for f in findings] == [("comment", 3, "# note")]


def test_shell_fallback_keeps_unparsable_interpreter_chunks_visible() -> None:
    source = 'X=$(git show a:b 2>/dev/null \\\n  || echo "{}")\npython3 -c "$(cat <<EOF\nprint(1)\nEOF\n)"\n'
    assert any(f.kind == "coverage-error" for f in scan("a.sh", source, "bash"))


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ("gh pr create --title t \\\n  --body \"$(cat <<'EOF'\n# Heading is PR text\nEOF\n)\"\n", []),
        ("BODY=$(cat <<EOF | awk '{print}'\ntext\nEOF\n)\n", []),
        ("X=\"$(python3 - <<'PY'\nimport os  # note\nPY\n)\"\n", ["comment"]),
    ],
)
def test_heredoc_inside_command_substitution(source: str, kinds: list) -> None:
    assert [f.kind for f in scan("a.sh", source, "bash")] == kinds


def test_shell_list_operators_inside_substitution_do_not_hide_inline_code() -> None:
    source = 'X=$(a | b \\\n  || true)\nY=$(echo "$L" | python3 -c "import sys  # note" || echo "")\n'
    assert [(f.kind, f.text) for f in scan("a.sh", source, "bash")] == [("comment", "# note")]


@pytest.mark.parametrize(
    ("body", "kinds"),
    [("Escaped \\`code\\` and \\$(not run)\n", []), ("Real `date`\n", ["coverage-error"])],
)
def test_unquoted_heredoc_ignores_escaped_substitutions(body: str, kinds: list) -> None:
    source = "cat <<EOF\n" + body + "EOF\n"
    assert [f.kind for f in scan("a.sh", source, "bash")] == kinds


def test_uv_run_interpreter_with_dynamic_script_arguments() -> None:
    source = 'uv run python -c "import sys  # note" "$RUN_ID"\n'
    assert [(f.kind, f.text) for f in scan("a.sh", source, "bash")] == [("comment", "# note")]


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ('uv pip install --python "$venv/bin/python" "$wheel" && python3 -c "import sys  # note"\n', ["comment"]),
        ("cat > out.md << EOF\n# Title\nGenerated on $(date).\nEOF\n", []),
        ("cat > out.md << EOF\nRun $(echo a # hidden)\nEOF\n", ["coverage-error"]),
        ('python3 - << EOF\nprint("$(date)")\nEOF\n', ["coverage-error"]),
    ],
)
def test_inert_uv_subcommands_and_simple_data_heredoc_substitutions(source: str, kinds: list) -> None:
    assert [f.kind for f in scan("a.sh", source, "bash")] == kinds


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('import subprocess\nsubprocess.run(["perl", "-e", "# hello"])\n', "payload-error"),
        ('import subprocess\nsubprocess.run(["sudo", "python3", "-c", "# hello"])\n', "comment"),
        ('import subprocess\nsubprocess.run(["-c", "# hi"], executable="python3")\n', "payload-error"),
        ('import os\nos.system("echo hi # there")\n', "comment"),
        ('import os\nos.popen("echo hi # there")\n', "comment"),
        ('import asyncio\nasyncio.create_subprocess_shell("echo hi # there")\n', "comment"),
        ('import subprocess\nsubprocess.run(["echo hi # there"], shell=True)\n', "comment"),
        ('import subprocess\nsubprocess.run(["uv", "tool", "run", "python", "-c", "# hello"])\n', "comment"),
        ('import subprocess\nsubprocess.run(["timeout", "5", "python3", "-c", "x = 1  # n"])\n', "comment"),
        ('import os\nos.execvp("python3", ["python3", "-c", code])\n', "payload-error"),
        ('from pathlib import Path\nPath("o.html").write_bytes(b"<!-- hi -->")\n', "comment"),
        ('open("o.html", "w").write("<!-- hi -->")\n', "comment"),
        ('with open("o.html", "w") as f:\n    f.write("<!-- hi -->")\n', "comment"),
        ('from pathlib import Path\np = Path("/tmp/o")\np.with_suffix(".html").write_text("<!-- hi -->")\n', "comment"),
    ],
)
def test_python_process_and_html_sinks_fail_closed(source: str, kind: str) -> None:
    assert [f.kind for f in scan("a.py", source, "python")] == [kind]


@pytest.mark.parametrize(
    "source",
    ['import subprocess\nsubprocess.run(["git", "-c", "user.name=x", "status"])\n', 'open("o.html").read()\n'],
)
def test_data_process_and_html_reads_stay_clean(source: str) -> None:
    assert scan("a.py", source, "python") == []


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("bash --command '# hello'\n", "comment"),
        ("uvx python -c '# hello'\n", "comment"),
        ("uv tool run python -c '# hello'\n", "comment"),
        ("command python -c '# hello'\n", "comment"),
        ("sudo bash -c '# hello'\n", "comment"),
        ("nice -n 5 python -c 'x'\n", "coverage-error"),
        ("perl -e 'print 1 # x'\n", "coverage-error"),
        ("perl -ne 'print # x'\n", "coverage-error"),
        ("perl -e\n", "coverage-error"),
        ('perl -e "$CODE"\n', "coverage-error"),
        ("/usr/bin/time -l bash -c '# hello'\n", "comment"),
        ("/usr/bin/time -v bash -c 'x'\n", "coverage-error"),
        ("time bash -c 'x'\n", "coverage-error"),
    ],
)
def test_shell_wrappers_and_unmodeled_interpreters_fail_closed(source: str, kind: str) -> None:
    assert [f.kind for f in scan("a.sh", source, "bash")] == [kind]


@pytest.mark.parametrize(
    "source",
    [
        "/usr/bin/time -l perl -e 'alarm shift; exec @ARGV' 300 uv run -- benchbox run\n",
        "/usr/bin/time -p ruby -e 'puts 1'\n",
    ],
)
def test_unmodeled_inline_source_without_a_comment_marker_is_accepted(source: str) -> None:
    assert scan("a.sh", source, "bash") == []


@pytest.mark.parametrize(
    ("path", "source", "lang"),
    [
        (
            "azure-pipelines.yml",
            "steps:\n  - script: |\n      curl -LsSf https://astral.sh/uv/install.sh | sh\n      benchbox run --platform duckdb\n",
            "yaml",
        ),
        ("audit.json", '{"script": "_project/audits/replay.py"}\n', "json"),
    ],
)
def test_shell_script_keys_without_comments_are_clean(path: str, source: str, lang: str) -> None:
    assert scan(path, source, lang) == []


@pytest.mark.parametrize(
    ("path", "source", "lang", "kind"),
    [
        ("docker-compose.yml", "services:\n  a:\n    command: bash -c '# hello'\n", "yaml", "comment"),
        ("docker-compose.yml", 'services:\n  a:\n    entrypoint: ["bash", "-c", "# hello"]\n', "yaml", "comment"),
        ("ci.yml", "jobs:\n  a:\n    script: doStuff(); // explain\n", "yaml", "coverage-error"),
        ("ci.yml", "jobs:\n  a:\n    script: run // explain\n", "yaml", "coverage-error"),
        ("ci.yml", "jobs:\n  a:\n    script: |\n      make test # explain\n", "yaml", "comment"),
        (".gitlab-ci.yml", "test:\n  script:\n    - make lint\n    - make test # explain\n", "yaml", "comment"),
        ("package.json", '{"scripts": {"x": "echo hi # there"}}\n', "json", "comment"),
    ],
)
def test_structured_command_keys_are_scanned(path: str, source: str, lang: str, kind: str) -> None:
    assert [f.kind for f in scan(path, source, lang)] == [kind]


@pytest.mark.skipif(not (ROOT / "_project/scripts/build_joinorder_data.py").exists(), reason=RELEASE_TREE_SKIP)
def test_reviewed_joinorder_copy_where_clause_is_an_integer_id_list() -> None:
    tree = ast.parse((ROOT / "_project/scripts/build_joinorder_data.py").read_text(encoding="utf-8"))
    assignments = {
        node.targets[0].id: node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
    }
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "copy_table_to_csv"
    ]
    assert calls
    for call in calls:
        for keyword in call.keywords:
            if keyword.arg == "sql_where":
                assert isinstance(keyword.value, ast.Name)
                value = assignments[keyword.value.id]
                assert isinstance(value, ast.JoinedStr)
                text = ast.unparse(value)
                assert "id IN (" in text and "str(value) for value in table_ids" in text


@pytest.mark.parametrize("source", ['<p>{/"/.test(s)}</p>\n', "<p>{/{/.test(s)}</p>\n", "<p>{a / b}</p>\n"])
def test_astro_regex_literal_without_comment_tokens_is_not_a_coverage_error(source: str) -> None:
    assert scan("a.astro", source, "astro") == []


def test_astro_unterminated_frontmatter_is_a_coverage_error() -> None:
    findings = scan("a.astro", "---\nconst a = 1;\n<p>x</p>\n", "astro")
    assert [f.kind for f in findings] == ["coverage-error"]


def test_myst_list_table_content_is_scanned_and_postlist_is_display_only() -> None:
    table = "````{list-table}\n:header-rows: 1\n\n* - Name\n  - Example\n* - a\n  - ```python\n    x = 1  # note\n    ```\n````\n"
    assert [f.text for f in scan("docs/a.md", table, "examples")] == ["# note"]
    assert scan("docs/blog/index.md", "```{postlist}\n:list-style: none\n```\n", "examples") == []


def test_myst_eval_rst_content_is_scanned_like_an_rst_page() -> None:
    source = "```{eval-rst}\n.. code-block:: python\n\n   x = 1  # note\n```\n"
    assert [f.text for f in scan("docs/a.md", source, "examples")] == ["# note"]
    assert scan("docs/blog/index.md", "```{eval-rst}\n* `Archive <archive.html>`_\n```\n", "examples") == []


@pytest.mark.parametrize(
    ("path", "source", "lang"),
    [
        ("a.py", 'import subprocess\nsubprocess.run(["mytool", "-c", "# hello"])\n', "python"),
        ("a.py", 'import subprocess\nsubprocess.run("echo hi # there", shell=flag)\n', "python"),
        ("a.py", 'import subprocess\nsubprocess.run(["echo hi # there"], shell=flag)\n', "python"),
        ("a.py", 'import subprocess\nsubprocess.run(["psql", "--command=SELECT 1 -- hi"])\n', "python"),
        ("a.py", 'import subprocess\nsubprocess.run(["node", "--eval=// hi"])\n', "python"),
        ("a.sh", "bash --command='# hello'\n", "bash"),
        ("a.sh", "node -e'// hi'\n", "bash"),
        ("a.sh", "lua -e '-- hi'\n", "bash"),
        ("a.sh", "deno eval '// hi'\n", "bash"),
        ("a.sh", "bun -e '// hi'\n", "bash"),
        ("a.sh", "php -r '# hi'\n", "bash"),
        ("a.sh", "php -r '?> <!-- hi -->'\n", "bash"),
        ("a.sh", "Rscript -e '# hi'\n", "bash"),
        ("a.sh", "powershell -c '# hi'\n", "bash"),
        ("a.py", 'from pathlib import Path\n(Path("d").joinpath("o.html")).write_text("<!-- hi -->")\n', "python"),
        ("ci.yml", 'job:\n  script: "call();// hi"\n', "yaml"),
    ],
)
def test_unmodeled_executable_forms_fail_closed(path: str, source: str, lang: str) -> None:
    assert [f.kind for f in scan(path, source, lang)] in (["payload-error"], ["coverage-error"])


@pytest.mark.parametrize(
    ("path", "source", "lang", "text"),
    [
        ("a.py", 'import subprocess\nsubprocess.run(["sqlite3", "a.db", "SELECT 1 -- hi"])\n', "python", "-- hi"),
        ("a.py", 'import subprocess\nsubprocess.run(["duckdb", "a.db", "SELECT 1 -- hi"])\n', "python", "-- hi"),
        ("x.yml", "a:\n  entry: bash -c '# hello'\n", "yaml", "# hello"),
        (
            "a.py",
            'import subprocess\nsubprocess.run(["docker", "exec", "c", "bash", "-c", "# hi"])\n',
            "python",
            "# hi",
        ),
        ("a.sh", "docker exec c bash -c '# hi'\n", "bash", "# hi"),
        ("a.sh", "sqlite3 a.db 'SELECT 1 -- hi'\n", "bash", "-- hi"),
        ("a.sh", "psql -c 'SELECT 1 -- hi'\n", "bash", "-- hi"),
        ("a.sh", "bash -ce '# hi'\n", "bash", "# hi"),
    ],
)
def test_sql_clients_entry_keys_and_nested_commands_are_scanned(path: str, source: str, lang: str, text: str) -> None:
    assert [f.text for f in scan(path, source, lang)] == [text]


@pytest.mark.parametrize(
    ("path", "source", "lang"),
    [
        ("a.py", 'import subprocess\nsubprocess.run(["git", "-c", "user.name=x", "commit"])\n', "python"),
        ("a.py", 'import subprocess\nsubprocess.run(["docker", "run", "-e", "A=1", "img"])\n', "python"),
        ("a.py", 'import subprocess\nsubprocess.run(["ls", "-l"], shell=False)\n', "python"),
        ("a.sh", "perl script.pl --verbose\n", "bash"),
        ("a.sh", "sqlite3 a.db 'SELECT 1'\n", "bash"),
    ],
)
def test_data_flags_and_comment_free_sources_stay_clean(path: str, source: str, lang: str) -> None:
    assert scan(path, source, lang) == []


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ('LEVELS=($(printf "%s\\n" 1 2 | awk -v max="$MAX" \'$1 <= max\' | sort -nu))\n', []),
        ('if ! awk "BEGIN { exit !($s >= 1) }"; then\n  exit 1\nfi\n', ["coverage-error"]),
        ("if ! awk -v s=\"$s\" 'BEGIN { exit !(s >= 1) }'; then\n  exit 1\nfi\n", []),
        ("LEVELS=($(psql -c 'SELECT 1 -- note'))\n", ["coverage-error"]),
        ("echo x | python3 )\n", ["coverage-error"]),
        ("echo '# hidden' | perl )\n", ["coverage-error"]),
        ("echo x | perl )\n", []),
        ("echo x | cat )\n", []),
        ("echo '| python3'\n", []),
    ],
)
def test_unparseable_shell_chunks_fail_closed_only_when_they_can_hold_a_comment(source: str, kinds: list) -> None:
    assert [f.kind for f in scan("a.sh", source, "bash")] == kinds


def test_heredoc_inside_command_substitution_is_skipped_as_data() -> None:
    source = "BODY=$(cat <<EOF | awk '{print}'\nIt's data\nEOF\n)\necho \"$BODY\"\n"
    assert scan("a.sh", source, "bash") == []


@pytest.mark.parametrize(
    ("path", "source", "lang", "kinds"),
    [
        ("a.sh", "ruby -I lib -e '# hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "ruby -r set -e '# hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "osascript -l JavaScript -e '// hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "php -B '# hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "php -R '# hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "node -p'// hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "find . -exec sh -c '# hi' +\n", "bash", ["comment"]),
        (
            "a.py",
            'import subprocess\nsubprocess.run(["find", ".", "-exec", "sh", "-c", "# hi", ";"])\n',
            "python",
            ["comment"],
        ),
        (
            "a.py",
            'import subprocess\nsubprocess.run(["find", ".", "-exec", "rm", "{}", ";"])\n',
            "python",
            ["payload-error"],
        ),
        ("a.sh", 'perl script.pl "$x" --verbose\n', "bash", []),
        ("a.sh", "ruby -I lib -e 'puts 1'\n", "bash", []),
        ("a.py", 'import subprocess\nsubprocess.run(["find", ".", "-name", "*.py"])\n', "python", []),
    ],
)
def test_interpreter_options_before_inline_source_and_find_exec(path: str, source: str, lang: str, kinds: list) -> None:
    assert [f.kind for f in scan(path, source, lang)] == kinds


@pytest.mark.parametrize(
    ("path", "source", "lang", "kinds"),
    [
        ("a.sh", "find sh -exec perl -e '# hi' \\;\n", "bash", ["coverage-error"]),
        ("a.sh", "find . -name sh -exec perl -e '# hi' \\;\n", "bash", ["coverage-error"]),
        ("a.sh", "find psql -exec perl -e '# hi' \\;\n", "bash", ["coverage-error"]),
        ("a.sh", "find . -exec $DYN -c '# hi' \\;\n", "bash", ["coverage-error"]),
        (
            "a.py",
            'import subprocess\nsubprocess.run(["find", "sh", "-exec", "perl", "-e", "# hi", ";"])\n',
            "python",
            ["payload-error"],
        ),
        ("a.sh", "deno eval --ext=ts 'console.log(1) // hi'\n", "bash", ["coverage-error"]),
        ("a.sh", "find . -name sh -print\n", "bash", []),
        ("a.sh", "deno eval --ext=ts 'console.log(1)'\n", "bash", []),
    ],
)
def test_find_exec_and_deno_eval_options_are_read_in_order(path: str, source: str, lang: str, kinds: list) -> None:
    assert [f.kind for f in scan(path, source, lang)] == kinds


@pytest.mark.parametrize("error", [AssertionError, AttributeError, IndexError, TypeError])
def test_bashlex_internal_errors_count_as_parse_failures(monkeypatch: pytest.MonkeyPatch, error: type) -> None:
    import comment_payloads

    def crash(_source: str) -> None:
        raise error("bashlex internal failure")

    monkeypatch.setattr(comment_payloads.bashlex, "parse", crash)
    assert [f.kind for f in scan("a.sh", "bash -c '# hi'\n", "bash")] == ["coverage-error"]
    assert scan("a.sh", "awk '{print}' input.txt\n", "bash") == []


def test_unparseable_chunk_with_perl_pod_or_ruby_block_comment_fails_closed() -> None:
    perl = "LEVELS=($(perl -e '1;\n=pod\nnote\n=cut\n'))\n"
    ruby = "LEVELS=($(ruby -e 'x = 1\n=begin\nnote\n=end\n'))\n"
    assert [f.kind for f in scan("a.sh", perl, "bash")] == ["coverage-error"]
    assert [f.kind for f in scan("a.sh", ruby, "bash")] == ["coverage-error"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("# Title\n\n{/* explanation */}\n", [(3, "{/* explanation */}")]),
        ("{ /* explanation */ }\n", [(1, "{ /* explanation */ }")]),
        ("{/* first */}\n\n{/* second */}\n", [(1, "{/* first */}"), (3, "{/* second */}")]),
        ("<div>\n  {/* explanation */}\n</div>\n", [(2, "{/* explanation */}")]),
        ("{/* multi\nline */}\n", [(1, "{/* multi\nline */}")]),
    ],
)
def test_mdx_jsx_comments_are_found(source: str, expected: list[tuple[int, str]]) -> None:
    findings = scan("website/src/content/docs/page.mdx", source, "mdx")
    assert [(f.kind, f.line, f.text) for f in findings] == [("comment", *item) for item in expected]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("`{/* inline */}`", []),
        ("`{ /* inline */ }`", []),
        ("``{/* inline */}``", []),
        ("`{/* inline\ncomment */}`\n{/* visible */}", [(3, "{/* visible */}")]),
        (r"\`{/* visible */}`", [(1, "{/* visible */}")]),
    ],
)
def test_mdx_jsx_comments_ignore_inline_code(source: str, expected: list[tuple[int, str]]) -> None:
    findings = scan("website/src/content/docs/page.mdx", source, "mdx")
    assert [(finding.line, finding.text) for finding in findings] == expected


def test_mdx_prose_and_fences_are_scanned_once() -> None:
    source = "```python\n# explanation\n```\n\n{/* prose */}\n"
    findings = scan("website/src/content/docs/page.mdx", source, "mdx")
    assert [(f.line, f.text) for f in findings] == [(2, "# explanation"), (5, "{/* prose */}")]


@pytest.mark.parametrize(
    "source",
    [
        "import regulations are strict\n",
        "export controls are important\n",
        "export types are important\n",
        "export interfaces are important\n",
        "export enums are important\n",
        "export namespaces are important\n",
        "export declares are important\n",
        "export abstracts are important\n",
        "important notes follow\n",
    ],
)
def test_mdx_prose_import_lookalikes_are_not_code(source: str) -> None:
    assert scan("website/src/content/docs/page.mdx", source, "mdx") == []


@pytest.mark.parametrize(
    ("source", "comment"),
    [
        ("export type Config = {\n  value: string; // explanation\n};\n", "// explanation"),
        ("export interface Config {\n  value: string; // explanation\n}\n", "// explanation"),
        ("export enum Config {\n  Value, // explanation\n}\n", "// explanation"),
        ("export namespace Config {\n  export const value = 1; // explanation\n}\n", "// explanation"),
        ("export declare const config: string; // explanation\n", "// explanation"),
        ("export abstract class Config { // explanation\n}\n", "// explanation"),
    ],
)
def test_mdx_type_like_exports_reach_typescript_scanner(source: str, comment: str) -> None:
    path = "website/src/content/docs/page.mdx"
    findings = scan_sources(ROOT, {path: source.encode()}, policy())
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", comment)]


@pytest.mark.parametrize(
    ("source", "comment"),
    [
        ("export /* hidden */ const value = 1;", "/* hidden */"),
        ("import /* hidden */ './x.js';", "/* hidden */"),
        ("import /*\n hidden\n*/ './x.js';", "/*\n hidden\n*/"),
        ("import\n  React\n  from 'react'; /* hidden */", "/* hidden */"),
    ],
)
def test_mdx_esm_intertoken_comments_are_reported(source: str, comment: str) -> None:
    path = "website/src/content/docs/page.mdx"
    findings = scan_sources(ROOT, {path: source.encode()}, policy())
    assert [(finding.kind, finding.text) for finding in findings] == [("comment", comment)]


YAML_COMPOSE_SOURCES = [
    "a: 1\nb: [x, y]\nc: {d: e}\n",
    "run: |\n  echo ok\nlist:\n  - id: one\n    sql: SELECT 1\n",
    "base: &anchor\n  k: v\nuse: *anchor\nother: *anchor\n",
    "first: 1\n---\nsecond: 2\n---\n- third\n",
    "'quoted': \"double\"\nplain: text\nempty:\n",
    "",
    "--- !custom\nk: !!str 5\n",
]


def yaml_shape(node: yaml.Node | None, seen: dict[int, int] | None = None) -> object:
    seen = {} if seen is None else seen
    if node is None:
        return None
    if id(node) in seen:
        return ("alias", seen[id(node)])
    seen[id(node)] = len(seen)
    if isinstance(node, yaml.ScalarNode):
        return (node.tag, node.value, node.start_mark.line, node.start_mark.column)
    if isinstance(node, yaml.SequenceNode):
        return (node.tag, node.start_mark.line, [yaml_shape(item, seen) for item in node.value])
    return (node.tag, node.start_mark.line, [(yaml_shape(k, seen), yaml_shape(v, seen)) for k, v in node.value])


@pytest.mark.parametrize("source", YAML_COMPOSE_SOURCES)
@pytest.mark.parametrize("lang", ["yaml", "json"])
@pytest.mark.parametrize("accelerated", [True, False])
def test_compose_yaml_matches_reference_loader(
    source: str, lang: str, accelerated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from comment_payloads import compose_yaml

    if not accelerated:
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    try:
        expected = (
            list(yaml.compose_all(source, Loader=yaml.SafeLoader))
            if lang == "yaml"
            else [yaml.compose(source, Loader=yaml.SafeLoader)]
        )
    except yaml.YAMLError as exc:
        with pytest.raises(type(exc)) as raised:
            compose_yaml(source, lang)
        assert str(raised.value) == str(exc)
        return
    assert [yaml_shape(tree) for tree in compose_yaml(source, lang)] == [yaml_shape(tree) for tree in expected]


@pytest.mark.parametrize(
    "source",
    ["query: [invalid", "a: b: c", "key: *missing", "\tkey: 1", "a: 'unterminated", "- a\nb: c", "a: \x01"],
)
@pytest.mark.parametrize("accelerated", [True, False])
def test_compose_yaml_error_text_matches_reference_loader(
    source: str, accelerated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from comment_payloads import compose_yaml

    if not accelerated:
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    with pytest.raises(yaml.YAMLError) as reference:
        list(yaml.compose_all(source))
    with pytest.raises(yaml.YAMLError) as actual:
        compose_yaml(source, "yaml")
    assert str(actual.value) == str(reference.value)


PYTHON_BINDING_SOURCE = """
import subprocess as sp
from os import system as run_shell
cmd = "ls"
def outer(arg, *rest, key=1):
    inner = lambda value: sp.run([value])
    class Box:
        attr = cmd
        def method(self):
            local = (walrus := 1)
            run_shell(local)
            return [item for item in rest]
    async def later():
        sp.call(["echo", arg])
    return Box, inner, later
for loop in range(3):
    sp.run(["x", str(loop)])
"""


def test_python_bindings_scope_and_calls_match_ancestor_walk() -> None:
    from comment_execution import SCOPE_NODES, PythonBindings

    tree = ast.parse(PYTHON_BINDING_SOURCE)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def reference_scope(node: ast.AST) -> ast.AST | None:
        node = parents.get(node)
        while node is not None and not isinstance(node, SCOPE_NODES):
            node = parents.get(node)
        return node

    bindings = PythonBindings(tree)
    assert bindings.parents == parents
    assert bindings.calls == [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    expected: dict[tuple[ast.AST | None, str], list[object]] = {}
    for node in ast.walk(tree):
        scope = reference_scope(node)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            parent = parents.get(node)
            value = parent.value if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) else None
            expected.setdefault((scope, node.id), []).append(value)
        elif isinstance(node, ast.arg):
            expected.setdefault((scope, node.arg), []).append(None)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            expected.setdefault((scope, node.name), []).append(None)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                module = node.module if isinstance(node, ast.ImportFrom) else alias.name
                actor = f"{module}.{alias.name}" if isinstance(node, ast.ImportFrom) else f"module:{module}"
                expected.setdefault((scope, name), []).append(actor)
    assert dict(bindings.bindings) == expected
    assert all(bindings.scope(node) is reference_scope(node) for node in ast.walk(tree))


FIXTURE_SOURCE = 'import subprocess\n\n\ndef run(x):\n    subprocess.run(f"{x} echo hi", shell=True)\n'
FIXTURE_TEXT = "unresolved executable source: f'{x} echo hi'"


@pytest.fixture(autouse=True)
def local_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def fixture_finding(source: str = FIXTURE_SOURCE, path: str = "a.py") -> Finding:
    (finding,) = scan(path, source, "python")
    return finding


def fixture_entry(path: str = "a.py", **changes: object) -> dict:
    finding = fixture_finding()
    entry = {
        **exception(
            FIXTURE_TEXT,
            path=path,
            symbol=finding.symbol,
            kind="fixture",
            payload=finding.payload,
            finding_kind="payload-error",
            consumer=path,
        ),
        **changes,
    }
    del entry["expires"]
    return entry


def stage_fixture_commit(tmp_path: Path, entries: list[dict], files: dict[str, str]) -> str:
    base = git_repo(tmp_path, "x = 1\n")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(exceptions=entries)), encoding="utf-8")
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json", *files], check=True)
    return base


def staged_args(tmp_path: Path, base: str, *extra: str) -> list[str]:
    return ["--root", str(tmp_path), "--mode", "strict", "--base", base, "--staged", *extra]


ACCEPT = "--accept-same-commit-fixtures"


def test_same_commit_fixture_is_rejected_by_default_and_accepted_with_the_flag(tmp_path: Path) -> None:
    base = stage_fixture_commit(tmp_path, [fixture_entry()], {"a.py": FIXTURE_SOURCE})
    assert main(staged_args(tmp_path, base)) == 1
    assert main(staged_args(tmp_path, base, ACCEPT)) == 0


def test_same_commit_fixture_is_not_accepted_for_an_unchanged_file(tmp_path: Path) -> None:
    git_repo(tmp_path, "x = 1\n")
    (tmp_path / "b.py").write_text(FIXTURE_SOURCE, encoding="utf-8")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy()), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "b.py", "quality/comment-policy.json"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "-qm", "b"],
        check=True,
    )
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    args = staged_args(tmp_path, base, ACCEPT)
    assert main(args) == 1
    registered = policy(exceptions=[fixture_entry("b.py")])
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(registered), encoding="utf-8")
    (tmp_path / "a.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "quality/comment-policy.json"], check=True)
    assert main(args) == 1
    (tmp_path / "b.py").write_text(FIXTURE_SOURCE + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "b.py"], check=True)
    assert main(args) == 0


def test_same_commit_fixture_for_an_unchanged_file_is_rejected_whatever_its_consumer(tmp_path: Path) -> None:
    git_repo(tmp_path, "x = 1\n")
    (tmp_path / "b.py").write_text(FIXTURE_SOURCE, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "b.py"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "-qm", "b"],
        check=True,
    )
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    args = staged_args(tmp_path, base, ACCEPT)
    entry = fixture_entry("b.py", consumer="a.py")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(exceptions=[entry])), encoding="utf-8")
    (tmp_path / "a.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "quality/comment-policy.json"], check=True)
    assert main(args) == 1
    (tmp_path / "b.py").write_text(FIXTURE_SOURCE + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "b.py"], check=True)
    assert main(args) == 0


def test_same_commit_fixture_rejects_wrong_or_foreign_digest(tmp_path: Path) -> None:
    wrong = fixture_entry(payload="sha256:" + "0" * 64)
    base = stage_fixture_commit(tmp_path, [wrong], {"a.py": FIXTURE_SOURCE})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1
    foreign = 'import subprocess\n\n\ndef run(x):\n    subprocess.run(f"{x} echo other", shell=True)\n'
    entry = fixture_entry()
    (tmp_path / "a.py").write_text(foreign, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1
    assert entry["payload"] != fixture_finding(foreign).payload


def test_same_commit_fixture_is_not_reusable_for_another_path_or_finding(tmp_path: Path) -> None:
    entry = fixture_entry()
    base = stage_fixture_commit(tmp_path, [entry], {"a.py": FIXTURE_SOURCE, "b.py": FIXTURE_SOURCE})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1
    twice = FIXTURE_SOURCE + '\n\ndef again(x):\n    subprocess.run(f"{x} echo hi", shell=True)\n'
    (tmp_path / "a.py").write_text(twice, encoding="utf-8")
    (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "b.py"], check=True)
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1


def test_same_commit_fixture_rejects_inflated_count(tmp_path: Path) -> None:
    base = stage_fixture_commit(tmp_path, [fixture_entry(count=2)], {"a.py": FIXTURE_SOURCE})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1


def test_same_commit_acceptance_does_not_cover_directives(tmp_path: Path) -> None:
    directive = exception()
    base = stage_fixture_commit(tmp_path, [directive], {"a.py": "x = 1 # noqa: F401\n", "pyproject.toml": ""})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1


def test_same_commit_fixture_acceptance_is_refused_outside_a_staged_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = stage_fixture_commit(tmp_path, [fixture_entry()], {"a.py": FIXTURE_SOURCE})
    ci_args = ["--root", str(tmp_path), "--mode", "strict", "--base", base]
    assert main([*ci_args, ACCEPT]) == 2
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert main(staged_args(tmp_path, base, ACCEPT)) == 2


def test_ci_invocation_still_rejects_a_new_fixture_without_oracle_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = stage_fixture_commit(tmp_path, [fixture_entry()], {"a.py": FIXTURE_SOURCE})
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "-qm", "c"],
        check=True,
    )
    monkeypatch.setattr(check_comment_policy, "review_covers", lambda root: False)
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 1
    monkeypatch.setattr(check_comment_policy, "review_covers", lambda root: True)
    assert main(["--root", str(tmp_path), "--mode", "strict", "--base", base]) == 0


def test_only_the_commit_hook_requests_same_commit_fixture_acceptance() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["short-checks"]["steps"]
    runs = "\n".join(step.get("run", "") for step in steps)
    assert "comment-policy-runner.py" in runs
    assert "accept-same-commit" not in runs
    assert "--staged" not in runs
    parser_default = policy_runner.checker_command(
        Path("p"), Path("t"), Path("r"), "b" * 40, bootstrap=False, staged=True
    )
    assert ACCEPT not in parser_default
    assert ACCEPT in policy_runner.checker_command(
        Path("p"), Path("t"), Path("r"), "b" * 40, bootstrap=False, staged=True, accept_same_commit=True
    )


@pytest.mark.skipif(not (ROOT / ".pre-commit-config.yaml").exists(), reason=RELEASE_TREE_SKIP)
def test_commit_hook_requests_same_commit_fixture_acceptance() -> None:
    hooks = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    entries = [h["entry"] for repo in hooks["repos"] for h in repo["hooks"] if h["id"] == "comment-policy"]
    assert len(entries) == 1
    assert "--staged" in entries[0] and ACCEPT in entries[0]


def test_runner_forwards_same_commit_acceptance_only_to_a_checker_that_defines_it(tmp_path: Path) -> None:
    (tmp_path / "check_comment_policy.py").write_text("print('no option')\n", encoding="utf-8")
    assert not policy_runner.trusted_checker_supports_same_commit(tmp_path)
    (tmp_path / "check_comment_policy.py").write_text(
        "parser.add_argument('--accept-same-commit-fixtures')\n", encoding="utf-8"
    )
    assert policy_runner.trusted_checker_supports_same_commit(tmp_path)


def dated_policy(*expiries: str) -> dict:
    return load_policy(
        json.dumps(
            policy(exceptions=[exception(path=f"m{index}.py", expires=value) for index, value in enumerate(expiries)])
        ).encode()
    )


def test_registered_directive_expiries_are_not_concentrated_on_one_date() -> None:
    registered = load_policy((ROOT / "quality/comment-policy.json").read_bytes())
    dated = [
        entry["expires"] for entry in registered["exceptions"] if entry["kind"] == "directive" and "expires" in entry
    ]
    if not dated:
        return
    assert max(Counter(dated).values()) <= max(1, len(dated) // 10)


def test_date_only_renewal_counts_only_with_an_oracle_review() -> None:
    base = load_policy(json.dumps(policy(exceptions=[exception(expires="2027-02-15")])).encode())
    renewed = load_policy(json.dumps(policy(exceptions=[exception(expires="2027-08-16")])).encode())
    unchanged = counted_exceptions(base, base, reviewed=False, same_commit=False, changed=set())
    assert unchanged == base["exceptions"]
    assert counted_exceptions(renewed, base, reviewed=False, same_commit=False, changed={"a.py"}) == []
    assert counted_exceptions(renewed, base, reviewed=True, same_commit=False, changed=set()) == renewed["exceptions"]


def local_registry(*entries: dict) -> dict:
    return load_policy(json.dumps(policy(exceptions=list(entries))).encode())


def counts_locally(candidate: dict, *base: dict) -> bool:
    return counted_exceptions(
        local_registry(candidate), local_registry(*base), reviewed=False, same_commit=True, changed=set()
    ) == [candidate]


@pytest.fixture
def local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def test_local_check_counts_expiry_removal_for_a_directive_that_suppresses_nothing(local_env: None) -> None:
    hint = "/*+ BROADCAST(t) */"
    assert counts_locally(without_expiry(exception(hint, path="q.sql")), exception(hint, path="q.sql"))


def without_expiry(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if key != "expires"}


def test_local_check_refuses_expiry_removal_for_a_suppression(local_env: None) -> None:
    base = exception()
    candidate = without_expiry(base)
    assert not counted_exceptions(
        {"exceptions": [candidate]}, {"exceptions": [base]}, reviewed=False, same_commit=True, changed=set()
    )


def test_local_check_counts_a_later_expiry_date(local_env: None) -> None:
    assert counts_locally(exception(expires="2027-05-17"), exception(expires="2027-01-04"))


@pytest.mark.parametrize("candidate", ["2026-12-31", "not-a-date"])
def test_local_check_refuses_an_expiry_that_is_not_later(local_env: None, candidate: str) -> None:
    base = exception(expires="2027-01-04")
    assert not counted_exceptions(
        {"exceptions": [exception(expires=candidate)]},
        {"exceptions": [base]},
        reviewed=False,
        same_commit=True,
        changed=set(),
    )


def test_local_check_refuses_adding_an_expiry_to_an_undated_entry(local_env: None) -> None:
    base = without_expiry(exception("/*+ BROADCAST(t) */", path="q.sql"))
    candidate = exception("/*+ BROADCAST(t) */", path="q.sql", expires="2027-05-17")
    assert not counted_exceptions(
        {"exceptions": [candidate]}, {"exceptions": [base]}, reviewed=False, same_commit=True, changed=set()
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("path", "b.py"),
        ("text", "# noqa: E501"),
        ("kind", "fixture"),
        ("count", 2),
        ("owner", "someone-else"),
        ("consumer", "Makefile"),
    ],
)
def test_local_check_refuses_any_other_field_change_alongside_the_expiry(
    local_env: None, field: str, value: object
) -> None:
    base = exception(expires="2027-01-04")
    candidate = {**base, "expires": "2027-05-17", field: value}
    assert not counted_exceptions(
        {"exceptions": [candidate]}, {"exceptions": [base]}, reviewed=False, same_commit=True, changed=set()
    )


def notice_entry(**changes: object) -> dict:
    return {
        "path": "a.py",
        "symbol": "",
        "text": "# Derived from Apache Impala.",
        "kind": "notice",
        "consumer": "old.md",
        "necessity": "Attribution the upstream license requires.",
        "alternative": "None; the notice is required.",
        "owner": "maintainers",
        "removal": "Remove when the derived code is removed.",
        **changes,
    }


def repoint_commit(tmp_path: Path, candidate: dict, consumer_files: dict[str, str]) -> str:
    base_entry = notice_entry()
    git_repo(tmp_path, "x = 1  # Derived from Apache Impala.\n")
    (tmp_path / "old.md").write_text("old\n", encoding="utf-8")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(exceptions=[base_entry])), encoding="utf-8")
    git_run(tmp_path, "add", ".")
    git_run(tmp_path, "commit", "-qm", "with notice")
    base = git_run(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "quality/comment-policy.json").write_text(json.dumps(policy(exceptions=[candidate])), encoding="utf-8")
    for name, content in consumer_files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    git_run(tmp_path, "add", "quality/comment-policy.json", *consumer_files)
    return base


def test_local_check_counts_a_notice_repointed_to_a_staged_consumer(tmp_path: Path, local_env: None) -> None:
    base = repoint_commit(tmp_path, notice_entry(consumer="COPYRIGHT.md"), {"COPYRIGHT.md": "c\n"})
    assert main(staged_args(tmp_path, base)) == 1
    assert main(staged_args(tmp_path, base, ACCEPT)) == 0


def test_local_check_counts_a_notice_repointed_to_a_consumer_in_the_base_tree(tmp_path: Path, local_env: None) -> None:
    base = repoint_commit(tmp_path, notice_entry(consumer="a.py"), {})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 0


def test_local_check_refuses_a_notice_repoint_to_a_missing_path(tmp_path: Path, local_env: None) -> None:
    base = repoint_commit(tmp_path, notice_entry(consumer="MISSING.md"), {})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("text", "# Derived from Apache Impala (changed)."),
        ("necessity", "Different necessity."),
        ("alternative", "Different alternative."),
        ("owner", "someone-else"),
        ("removal", "Different removal."),
        ("count", 2),
    ],
)
def test_local_check_refuses_a_notice_repoint_with_another_field_change(
    tmp_path: Path, local_env: None, field: str, value: object
) -> None:
    base = repoint_commit(tmp_path, notice_entry(consumer="COPYRIGHT.md", **{field: value}), {"COPYRIGHT.md": "c\n"})
    assert main(staged_args(tmp_path, base, ACCEPT)) == 1


def test_local_check_refuses_a_notice_repoint_in_ci(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = repoint_commit(tmp_path, notice_entry(consumer="COPYRIGHT.md"), {"COPYRIGHT.md": "c\n"})
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert main(staged_args(tmp_path, base, ACCEPT)) == 2
    registry = load_policy(json.dumps(policy(exceptions=[notice_entry(consumer="COPYRIGHT.md")])).encode())
    assert not counted_exceptions(
        registry,
        load_policy(json.dumps(policy(exceptions=[notice_entry()])).encode()),
        reviewed=False,
        same_commit=True,
        changed=set(),
    )


def test_local_check_refuses_a_directive_consumer_repoint(local_env: None) -> None:
    base = exception()
    assert not counted_exceptions(
        local_registry(exception(consumer="Makefile")),
        local_registry(base),
        reviewed=False,
        same_commit=True,
        changed=set(),
    )


def test_local_check_refuses_a_notice_repoint_without_the_local_flag(local_env: None) -> None:
    assert not counted_exceptions(
        local_registry(notice_entry(consumer="COPYRIGHT.md")),
        local_registry(notice_entry()),
        reviewed=False,
        same_commit=False,
        changed=set(),
    )


def test_local_check_counts_an_unchanged_notice_with_the_flag(local_env: None) -> None:
    assert counts_locally(notice_entry(), notice_entry())


def test_local_check_does_not_count_a_new_entry(local_env: None) -> None:
    assert not counted_exceptions(
        {"exceptions": [exception(path="new.py")]},
        {"exceptions": [exception()]},
        reviewed=False,
        same_commit=True,
        changed=set(),
    )


def test_expiry_acceptance_is_off_without_the_local_flag(local_env: None) -> None:
    assert not counted_exceptions(
        {"exceptions": [exception(expires="2027-05-17")]},
        {"exceptions": [exception(expires="2027-01-04")]},
        reviewed=False,
        same_commit=False,
        changed=set(),
    )


def test_expiry_acceptance_is_refused_in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    hint = "/*+ BROADCAST(t) */"
    assert not counted_exceptions(
        {"exceptions": [exception(expires="2027-05-17")]},
        {"exceptions": [exception(expires="2027-01-04")]},
        reviewed=False,
        same_commit=True,
        changed=set(),
    )
    assert not counted_exceptions(
        {"exceptions": [without_expiry(exception(hint, path="q.sql"))]},
        {"exceptions": [exception(hint, path="q.sql")]},
        reviewed=False,
        same_commit=True,
        changed=set(),
    )


def test_expiry_warning_starts_thirty_days_before_the_expiry_date() -> None:
    expiry = date(2027, 1, 4)
    registered = dated_policy(expiry.isoformat())
    assert expiring_policy_warnings(registered, expiry - timedelta(days=31)) == []
    assert len(expiring_policy_warnings(registered, expiry - timedelta(days=30))) == 1
    assert len(expiring_policy_warnings(registered, expiry - timedelta(days=1))) == 1
    assert "1 directive exception(s) expire on 2027-01-04" in expiring_policy_warnings(registered, expiry)[0]
    assert expiring_policy_warnings(registered, expiry + timedelta(days=1)) == []


def test_expiry_warnings_group_entries_by_date() -> None:
    registered = dated_policy("2027-01-04", "2027-01-04", "2027-01-18", "2028-01-01")
    warnings = expiring_policy_warnings(registered, date(2027, 1, 1))
    assert [warning.split(" directive")[0] for warning in warnings] == ["2", "1"]


def test_directive_is_valid_through_its_expiry_date_and_fails_the_next_day(monkeypatch: pytest.MonkeyPatch) -> None:
    registered = dated_policy("2027-01-04")

    class Today(date):
        current = date(2027, 1, 4)

        @classmethod
        def today(cls) -> date:
            return cls.current

    monkeypatch.setattr(check_comment_policy, "date", Today)
    assert expired_policy_findings(registered) == []
    Today.current = date(2027, 1, 5)
    assert [finding.kind for finding in expired_policy_findings(registered)] == ["policy-error"]


def test_expiring_directive_warning_does_not_fail_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    git_repo(tmp_path, "# noqa: F401\n")
    soon = (date.today() + timedelta(days=5)).isoformat()
    (tmp_path / "quality/comment-policy.json").write_text(
        json.dumps(policy(exceptions=[exception(consumer="a.py", expires=soon)])), encoding="utf-8"
    )
    assert main(["--root", str(tmp_path), "--mode", "report"]) == 0
    assert f"comment-policy: warning: 1 directive exception(s) expire on {soon}" in capsys.readouterr().out


def test_expiry_warning_is_an_annotation_in_ci(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    git_repo(tmp_path, "# noqa: F401\n")
    soon = (date.today() + timedelta(days=5)).isoformat()
    (tmp_path / "quality/comment-policy.json").write_text(
        json.dumps(policy(exceptions=[exception(consumer="a.py", expires=soon)])), encoding="utf-8"
    )
    assert main(["--root", str(tmp_path), "--mode", "report"]) == 0
    assert f"::warning::1 directive exception(s) expire on {soon}" in capsys.readouterr().out


def test_date_only_renewal_is_not_effective_without_oracle_review(tmp_path: Path) -> None:
    git_repo(tmp_path, "# noqa: F401\n")
    soon = (date.today() + timedelta(days=5)).isoformat()
    registry = tmp_path / "quality/comment-policy.json"
    registry.write_text(json.dumps(policy(exceptions=[exception(consumer="a.py", expires=soon)])), encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "quality/comment-policy.json"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=F", "-c", "user.email=f@e.invalid", "commit", "-qm", "dated"],
        check=True,
    )
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    args = ["--root", str(tmp_path), "--mode", "strict", "--base", base]
    assert main(args) == 0
    renewed = (date.today() + timedelta(days=400)).isoformat()
    registry.write_text(json.dumps(policy(exceptions=[exception(consumer="a.py", expires=renewed)])), encoding="utf-8")
    assert main(args) == 1


NOTICE_PATH = "benchbox/_binaries/vendor/tools/PATCHES.md"
FIXTURE_IDENTITY = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false"]


def run_git(root: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *FIXTURE_IDENTITY, *args], check=check, capture_output=True, encoding="utf-8"
    ).stdout.strip()


def commit_paths(root: Path, message: str) -> str:
    run_git(root, "add", "-A", "--", "quality", "benchbox", "a.py")
    run_git(root, "commit", "-qm", message)
    return run_git(root, "rev-parse", "HEAD")


def stale_branch_with_moved_develop(tmp_path: Path, develop_drops_notice: bool) -> tuple[str, str]:
    branch_point, ledger = ownership_repo(tmp_path)
    run_git(tmp_path, "checkout", "-q", "-b", "develop-side")
    if develop_drops_notice:
        (tmp_path / NOTICE_PATH).unlink()
        ledger["notices"] = []
        (tmp_path / "quality/comment-cleanup-scope.json").write_text(json.dumps(ledger))
    (tmp_path / "benchbox/_binaries/vendor/tools/owned.py").write_text("z = 1\n")
    develop = commit_paths(tmp_path, "develop moves on")
    run_git(tmp_path, "update-ref", "refs/remotes/origin/develop", develop)
    run_git(tmp_path, "checkout", "-q", "-B", "feature", branch_point)
    return branch_point, develop


def staged_strict(root: Path, base: str) -> int:
    return check_comment_policy.main(["--root", str(root), "--mode", "strict", "--base", base, "--staged"])


def test_merging_a_develop_that_deleted_a_protected_notice_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    _, develop = stale_branch_with_moved_develop(tmp_path, develop_drops_notice=True)
    (tmp_path / "a.py").write_text("value = 2\n")
    commit_paths(tmp_path, "branch work")
    run_git(tmp_path, "merge", "--no-commit", "--no-ff", develop)
    assert resolve_base(tmp_path, None) == develop
    assert not (tmp_path / NOTICE_PATH).exists()
    assert staged_strict(tmp_path, develop) == 0


@pytest.mark.parametrize(
    "merging,change",
    [(False, "delete"), (False, "edit"), (True, "delete"), (True, "edit"), (True, "merged-commit-edit")],
)
def test_a_branch_that_changes_a_protected_notice_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], merging: bool, change: str
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    _, develop = stale_branch_with_moved_develop(tmp_path, develop_drops_notice=False)
    if change == "merged-commit-edit":
        run_git(tmp_path, "checkout", "-q", "-b", "evil", develop)
        (tmp_path / NOTICE_PATH).write_bytes(b"Modified upstream notice\n")
        merged = commit_paths(tmp_path, "develop plus a notice edit")
        run_git(tmp_path, "checkout", "-q", "feature")
        (tmp_path / "a.py").write_text("value = 2\n")
        commit_paths(tmp_path, "branch work")
        run_git(tmp_path, "merge", "--no-commit", "--no-ff", merged)
    else:
        if change == "delete":
            (tmp_path / NOTICE_PATH).unlink()
        else:
            (tmp_path / NOTICE_PATH).write_bytes(b"Modified upstream notice\n")
        commit_paths(tmp_path, "branch touches the notice")
        if merging:
            run_git(tmp_path, "merge", "--no-commit", "--no-ff", develop)
    base = resolve_base(tmp_path, None)
    assert base == (develop if merging else run_git(tmp_path, "merge-base", "origin/develop", "HEAD"))
    capsys.readouterr()
    assert staged_strict(tmp_path, base) == 2
    assert re.search(r"protected external notice|candidate notice|not tracked at the head", capsys.readouterr().err)


def test_a_branch_behind_develop_without_a_merge_in_progress_names_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    git_repo(tmp_path, "x = 1\n")
    original = run_git(tmp_path, "branch", "--show-current")
    run_git(tmp_path, "checkout", "-q", "--orphan", "unrelated")
    unrelated = commit_change(tmp_path, "x = 3\n")
    run_git(tmp_path, "update-ref", "refs/remotes/origin/develop", unrelated)
    run_git(tmp_path, "checkout", "-q", "-f", original)
    with pytest.raises(ValueError, match="behind origin/develop"):
        resolve_base(tmp_path, None)
