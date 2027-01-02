from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from tests.unit.scripts.test_release_releasable import TrunkHistory

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = REPO_ROOT / "scripts"
UV_LOCK_CHECKER = REPO_ROOT / "_project/scripts/check_uv_lock_revision.py"
SOUNDNESS_PATHS = REPO_ROOT / "_project/scripts/soundness_paths.py"
RELEASE_TREE_SKIP = "_project scripts are not in this checkout (release tree)"

spec = importlib.util.spec_from_file_location("release_flow", SCRIPTS / "release_flow.py")
release_flow = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = release_flow
spec.loader.exec_module(release_flow)

VERSION = "1.2.3"

CHANGELOG = """# Changelog

## [Unreleased]

## [1.2.3] - 2026-01-01

### Added

- A hand-curated entry that describes a user-visible change.

## [1.2.2] - 2025-12-01

### Added

- Earlier entry.
"""

LOCK = """version = 1
revision = 3
requires-python = ">=3.11"

[[package]]
name = "benchbox"
version = "{version}"
source = {{ editable = "." }}
"""

RELEASE_HISTORY = """RELEASE_DATES: Final[tuple[tuple[date, str], ...]] = (
    (date(2025, 12, 1), "1.2.2"),
)
_DATES: Final = [released for released, _ in RELEASE_DATES]
"""


def write_tree(root: Path, version: str = VERSION) -> Path:

    (root / "scripts").mkdir(parents=True, exist_ok=True)
    for name in ("update_version.py", "generate_changelog_entry.py", "release_flow.py", "changelog_fragments.py"):
        shutil.copy(SCRIPTS / name, root / "scripts" / name)
    (root / "benchbox" / "utils").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "benchbox"\nversion = "{version}"\nrequires-python = ">=3.11"\n\n'
        '[tool.ruff]\ntarget-version = "py311"\n',
        encoding="utf-8",
    )
    (root / "benchbox" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "README.md").write_text(f"# BenchBox\n\nCurrent release: v{version}.\n", encoding="utf-8")
    (root / "docs" / "README.md").write_text(f"Current release: `v{version}`. More text.\n", encoding="utf-8")
    (root / "benchbox" / "utils" / "VERSION_MANAGEMENT.md").write_text(
        f"Current release: `v{version}`.\n", encoding="utf-8"
    )
    (root / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8")
    (root / "uv.lock").write_text(LOCK.format(version=version), encoding="utf-8")
    (root / "benchbox" / "core" / "results").mkdir(parents=True, exist_ok=True)
    (root / release_flow.RELEASE_HISTORY_PATH).write_text(RELEASE_HISTORY, encoding="utf-8")
    write_schema_policy(root, "2.14")
    return root


def ok_runner(argv, cwd):
    return 0, ""


def failing_runner(script_name: str):
    def runner(argv, cwd):
        if any(Path(part).name == script_name for part in argv):
            return 1, f"{script_name} failed"
        return 0, ""

    return runner


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = write_tree(tmp_path)
    git(root, "init", "-q")
    git(root, "add", "--", "uv.lock")
    git(root, "commit", "-q", "-m", "Initial lock revision")
    git(root, "tag", "v1.2.2")
    return root


def test_check_passes_when_every_element_is_present(tree: Path) -> None:
    assert release_flow.run_checks(tree, VERSION, ok_runner) == []


COMPARE = "https://github.com/BenchBox-dev/BenchBox/compare/"
AMBIGUOUS_METADATA = [
    "  ## [1.2.3rc1] - 2025-12-15\n",
    "\t## [1.2.3rc1] - 2025-12-15\n",
    '[1.2.3rc1]: <https://example.invalid> "Candidate"\n',
    "[1.2.3rc1]:\n  https://example.invalid\n",
    '[1.2.3rc1]: https://example.invalid "Candidate\n  title"\n',
    f"[1.2.3]: {COMPARE}v1.2.2..v1.2.3rc1\n",
    f"[1.2.3]: {COMPARE}v1.2.2...v1.2.3%72c1?expand=1\n",
    "```markdown\n## [1.2.3rc1] - 2025-12-15\n```\n",
    "- ```markdown\n\t## [1.2.3rc1] - 2025-12-15\n  ## [1.2.3rc2] - 2025-12-16\n",
]


@pytest.mark.parametrize("extra", AMBIGUOUS_METADATA)
def test_release_check_and_rerun_refuse_ambiguous_release_metadata(
    tree: Path, extra: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = f"{CHANGELOG}\n{extra}"
    changelog = tree / "CHANGELOG.md"
    changelog.write_text(text, encoding="utf-8")

    assert any("ambiguous release metadata" in p for p in release_flow.run_checks(tree, VERSION, ok_runner))
    assert release_flow.prep(tree, VERSION, None, real_changelog_runner([])) != 0
    assert "ambiguous release metadata" in capsys.readouterr().out
    assert changelog.read_text(encoding="utf-8") == text


def test_fenced_release_metadata_is_refused_with_its_own_message(tree: Path) -> None:
    text = f"{CHANGELOG}\n```markdown\n## [1.2.3rc1] - 2025-12-15\n```\n"
    (tree / "CHANGELOG.md").write_text(text, encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any("ambiguous release metadata inside a code fence" in p for p in problems)


def test_indented_release_heading_is_refused_before_any_rewrite(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = CHANGELOG.replace("## [1.2.3]", "  ##  [1.2.3]")
    text += f"\n[1.2.3]: {COMPARE}v1.2.2...v1.2.3rc1\n"
    changelog = tree / "CHANGELOG.md"
    changelog.write_text(text, encoding="utf-8")
    write_fragment(tree)

    assert release_flow.prep(tree, VERSION, None, real_changelog_runner([])) != 0
    assert "ambiguous release metadata" in capsys.readouterr().out
    assert changelog.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("endpoints", ["v1.2.2...v1.2.3rc1", "v1.2.3rc1...v1.2.3"])
def test_release_check_and_rerun_reject_final_compare_links_to_prereleases(
    tree: Path, endpoints: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = f"{CHANGELOG}\n[1.2.3]: {COMPARE}{endpoints}\n"
    changelog = tree / "CHANGELOG.md"
    changelog.write_text(text, encoding="utf-8")

    assert any(
        "compare link [1.2.3] pointing to v1.2.3rc1" in p for p in release_flow.run_checks(tree, VERSION, ok_runner)
    )
    assert release_flow.prep(tree, VERSION, None, real_changelog_runner([])) != 0
    assert "compare link [1.2.3] pointing to v1.2.3rc1" in capsys.readouterr().out
    assert changelog.read_text(encoding="utf-8") == text


def test_release_check_recognizes_v_prefixed_prerelease_aliases(tree: Path) -> None:
    text = CHANGELOG.replace("## [1.2.2]", "## [v1.2.3-preview1] - 2025-12-15\n\n- Candidate notes.\n\n## [1.2.2]")
    text += f"\n[1.2.3rc]: {COMPARE}v1.2.2...v1.2.3rc\n"
    (tree / "CHANGELOG.md").write_text(text, encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any("heading [v1.2.3-preview1]" in problem for problem in problems)
    assert any("compare link [1.2.3rc]" in problem for problem in problems)


@pytest.mark.parametrize("label", ["1.2.3.dev1", "1.2.3rc1+local.7", "V1.2.3RC1", "1.2.3rc1.post1", "1.2.3.post1.dev2"])
def test_release_check_matches_every_pep440_prerelease_spelling(tree: Path, label: str) -> None:
    text = CHANGELOG.replace("## [1.2.2]", f"## [{label}] - 2025-12-15\n\n- Candidate notes.\n\n## [1.2.2]")
    text += f"\n[1.2.3]: {COMPARE}v1.2.2...v{label.lstrip('vV')}\n"
    (tree / "CHANGELOG.md").write_text(text, encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any(f"heading [{label}]" in p for p in problems)
    assert any("compare link [1.2.3] pointing to" in p for p in problems)


def test_release_check_accepts_post_releases_of_the_final(tree: Path) -> None:
    text = f"{CHANGELOG}\n[1.2.3.post1]: {COMPARE}v1.2.3...v1.2.3.post1\n"
    (tree / "CHANGELOG.md").write_text(text, encoding="utf-8")

    assert release_flow.run_checks(tree, VERSION, ok_runner) == []


def test_release_check_leaves_unrelated_markdown_in_historical_bodies_alone(tree: Path) -> None:
    body = "- Earlier entry.\n\n  - ```sh\n\tindented code\n  ```\n\n```text\n\tplain fence\n```\n"
    text = CHANGELOG.replace("- Earlier entry.\n", body)
    (tree / "CHANGELOG.md").write_text(text, encoding="utf-8")

    assert release_flow.run_checks(tree, VERSION, ok_runner) == []


def with_prerelease_remnants(text: str, heading: str | None, link: str | None) -> str:
    if heading:
        text = text.replace("## [1.2.2]", f"## [{heading}] - 2025-12-15\n\n- Candidate notes.\n\n## [1.2.2]")
    if link:
        text += f"\n[{link}]: https://github.com/BenchBox-dev/BenchBox/compare/v1.2.2...v{link}\n"
    return text


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize(("heading", "link"), [("1.2.3a1", None), (None, "1.2.3b2"), ("1.2.3rc3", "1.2.3b2")])
def test_release_check_refuses_same_base_prerelease_remnants(
    tree: Path, tagged: bool, heading: str | None, link: str | None
) -> None:
    text = with_prerelease_remnants(CHANGELOG, "1.2.2rc1", "1.2.2rc1")
    (tree / "CHANGELOG.md").write_text(with_prerelease_remnants(text, heading, link), encoding="utf-8")
    if tagged:
        for label in {heading, link} - {None}:
            git(tree, "tag", f"v{label}")

    problems = release_flow.run_checks(tree, VERSION, ok_runner, pre_tag=True)

    assert problems
    if heading:
        assert any(f"heading [{heading}]" in problem for problem in problems)
    if link:
        assert any(f"compare link [{link}]" in problem for problem in problems)
    assert not any("[1.2.2rc1]" in problem for problem in problems)


@pytest.mark.parametrize(
    ("relative_path", "needle", "replacement", "expected"),
    [
        ("pyproject.toml", f'version = "{VERSION}"', 'version = "1.2.4"', "pyproject.toml"),
        ("benchbox/__init__.py", VERSION, "1.2.4", "benchbox/__init__.py"),
        ("README.md", f"v{VERSION}", "v1.2.4", "README.md"),
        ("docs/README.md", f"v{VERSION}", "v1.2.4", "docs/README.md"),
        ("benchbox/utils/VERSION_MANAGEMENT.md", f"v{VERSION}", "v1.2.4", "VERSION_MANAGEMENT.md"),
        ("uv.lock", f'version = "{VERSION}"', 'version = "1.2.4"', "uv.lock"),
    ],
)
def test_check_fails_when_a_version_marker_is_stale(
    tree: Path, relative_path: str, needle: str, replacement: str, expected: str
) -> None:
    path = tree / relative_path
    path.write_text(path.read_text(encoding="utf-8").replace(needle, replacement, 1), encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize("relative_path", ["README.md", "uv.lock"])
def test_check_fails_when_a_version_marker_is_missing(tree: Path, relative_path: str) -> None:
    (tree / relative_path).write_text("nothing here\n", encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any(relative_path in problem for problem in problems), problems


def test_check_compares_lock_version_as_pep440(tmp_path: Path) -> None:
    root = write_tree(tmp_path, "1.3.0-rc.1")
    (root / "uv.lock").write_text(LOCK.format(version="1.3.0rc1"), encoding="utf-8")
    (root / "CHANGELOG.md").write_text(CHANGELOG.replace("1.2.3", "1.3.0-rc.1", 1), encoding="utf-8")

    assert release_flow.check_version_markers(root, "1.3.0-rc.1") == []


def test_check_fails_when_the_changelog_entry_is_missing(tree: Path) -> None:
    (tree / "CHANGELOG.md").write_text(CHANGELOG.replace("## [1.2.3]", "## [1.2.0]"), encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any("no '## [1.2.3]" in problem for problem in problems), problems


def test_check_fails_when_the_changelog_entry_is_an_uncurated_draft(tree: Path) -> None:
    draft = CHANGELOG.replace(
        "- A hand-curated entry that describes a user-visible change.",
        "- add a thing (#123)",
    )
    (tree / "CHANGELOG.md").write_text(draft, encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any("verbatim commit subjects" in problem for problem in problems), problems


def write_schema_policy(root: Path, current: str) -> None:
    policy = root / "benchbox" / "core" / "results" / "schema_policy.py"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(f'CURRENT_SCHEMA_VERSION = "{current}"\n', encoding="utf-8")


def test_check_fails_when_the_schema_policy_is_missing(tree: Path) -> None:
    (tree / "benchbox" / "core" / "results" / "schema_policy.py").unlink()

    problems = release_flow.check_changelog(tree, VERSION)

    assert any("schema_policy.py" in problem for problem in problems), problems


def test_check_fails_when_the_notes_name_a_stale_result_schema(tree: Path) -> None:
    write_schema_policy(tree, "2.14")
    notes = CHANGELOG.replace(
        "- A hand-curated entry that describes a user-visible change.",
        "- **Result bundles use schema 2.12.** Update readers.",
    )
    (tree / "CHANGELOG.md").write_text(notes, encoding="utf-8")

    problems = release_flow.run_checks(tree, VERSION, ok_runner)

    assert any("names result schema 2.12 but CURRENT_SCHEMA_VERSION is 2.14" in problem for problem in problems), (
        problems
    )


def test_check_accepts_notes_that_name_the_current_result_schema(tree: Path) -> None:
    write_schema_policy(tree, "2.14")
    notes = CHANGELOG.replace(
        "- A hand-curated entry that describes a user-visible change.",
        "- **Result bundles use schema 2.14.** Update readers.",
    )
    (tree / "CHANGELOG.md").write_text(notes, encoding="utf-8")

    assert release_flow.check_changelog(tree, VERSION) == []


def test_published_notes_and_next_writer_are_checked_separately(tree: Path, monkeypatch) -> None:
    monkeypatch.setitem(release_flow._PUBLISHED_RESULT_SCHEMAS, VERSION, "2.14")
    write_schema_policy(tree, "2.15")
    notes = CHANGELOG.replace(
        "A hand-curated entry that describes a user-visible change.", "Result files use schema 2.14."
    )
    (tree / "CHANGELOG.md").write_text(notes)
    assert any("pending release notes" in p for p in release_flow.check_changelog(tree, VERSION))
    directory = tree / "changelog.d"
    directory.mkdir(exist_ok=True)
    fragment = directory / "next-schema.json"
    entry = {"category": "added", "breaking": False, "text": "Result files use schema 2.15."}
    fragment.write_text(json.dumps({"schema": 1, "entries": [entry]}))
    assert release_flow.run_checks(tree, VERSION, ok_runner) == []
    errors = release_flow.run_checks(tree, VERSION, ok_runner, pre_tag=True)
    assert any("CURRENT_SCHEMA_VERSION is 2.15" in p for p in errors)
    assert any("still pending" in p for p in errors)
    (tree / "CHANGELOG.md").write_text(notes.replace("2.14", "2.15"))
    assert any("published notes" in p for p in release_flow.check_changelog(tree, VERSION))
    (tree / "CHANGELOG.md").write_text(notes)
    entry["text"] = "Result files use schema 2.13."
    fragment.write_text(json.dumps({"schema": 1, "entries": [entry]}))
    assert any("pending release notes" in p for p in release_flow.check_changelog(tree, VERSION))


def test_check_ignores_a_schema_named_only_as_the_previous_version(tree: Path) -> None:
    write_schema_policy(tree, "2.14")
    notes = CHANGELOG.replace(
        "- A hand-curated entry that describes a user-visible change.",
        "- **Result bundles use schema 2.14, up from schema 2.4.** Update readers.",
    )
    (tree / "CHANGELOG.md").write_text(notes, encoding="utf-8")

    assert release_flow.check_changelog(tree, VERSION) == []


@pytest.mark.parametrize("invalid_date", ["TBD", "2026-02-30", "2026-1-1"])
def test_check_rejects_an_invalid_changelog_date(tree: Path, invalid_date: str) -> None:
    (tree / "CHANGELOG.md").write_text(CHANGELOG.replace("2026-01-01", invalid_date), encoding="utf-8")
    assert any("valid YYYY-MM-DD" in problem for problem in release_flow.check_changelog(tree, VERSION))


@pytest.mark.skipif(not UV_LOCK_CHECKER.exists(), reason=RELEASE_TREE_SKIP)
def test_check_rejects_a_committed_lock_revision_downgrade(tree: Path) -> None:
    scripts = tree / "_project" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(UV_LOCK_CHECKER, scripts)
    (tree / "uv.lock").write_text(LOCK.format(version=VERSION).replace("revision = 3", "revision = 2"))
    git(tree, "add", "--", "uv.lock")
    git(tree, "commit", "-q", "-m", "Downgrade lock revision")
    git(tree, "tag", "v1.2.3")
    problems = release_flow.run_checks(tree, VERSION)
    assert any("DOWNGRADE" in problem for problem in problems), problems


def test_run_checks_can_skip_the_network_dependent_freshness_check(tree: Path) -> None:
    seen: list[str] = []

    def runner(argv, cwd):
        seen.append(" ".join(str(a) for a in argv))
        return 0, ""

    release_flow.run_checks(tree, VERSION, runner, skip_upstream_freshness=True)
    assert not any("check_sqlglot_upstream_freshness" in call for call in seen)
    assert not any("check_sqlglot_advisories" in call for call in seen)
    release_flow.run_checks(tree, VERSION, runner)
    assert any("check_sqlglot_upstream_freshness" in call for call in seen)
    assert any("check_sqlglot_advisories" in call for call in seen)


def test_run_checks_passes_the_line_to_freshness_and_keeps_the_advisory_check(tree: Path) -> None:
    seen: list[list[str]] = []

    def runner(argv, cwd):
        seen.append([str(a) for a in argv])
        return 0, ""

    release_flow.run_checks(tree, VERSION, runner, line="release/0.5.x")
    freshness = [call for call in seen if any("check_sqlglot_upstream_freshness" in a for a in call)]
    advisories = [call for call in seen if any("check_sqlglot_advisories" in a for a in call)]
    assert len(freshness) == 1 and freshness[0][-2:] == ["--line", "release/0.5.x"]
    assert len(advisories) == 1 and "--line" not in advisories[0]
    seen.clear()
    release_flow.run_checks(tree, VERSION, runner)
    assert not any("--line" in call for call in seen)


def test_check_main_forwards_the_line_option(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake(root: Path, version: str, **options: object) -> list[str]:
        captured.update(options)
        return []

    monkeypatch.setattr(release_flow, "run_checks", fake)
    assert release_flow.main(["check", "--version", VERSION, "--root", str(tree), "--line", "release/0.5.x"]) == 0
    assert captured["line"] == "release/0.5.x"


def test_check_pins_an_explicit_lock_baseline(tree: Path) -> None:
    expected = subprocess.check_output(["git", "rev-parse", "refs/tags/v1.2.2"], cwd=tree, text=True).strip()
    seen = []

    def runner(argv, cwd):
        seen.append(list(argv))
        return 0, ""

    assert release_flow.check_uv_lock_revision(tree, runner, "refs/tags/v1.2.2") == []
    assert seen[0][-2:] == ["--baseline-ref", expected]
    assert release_flow.check_uv_lock_revision(tree, runner, "refs/tags/missing")
    assert len(seen) == 1


@pytest.mark.skipif(not UV_LOCK_CHECKER.exists(), reason=RELEASE_TREE_SKIP)
def test_lock_baseline_cannot_be_replaced_to_hide_a_committed_downgrade(tree: Path) -> None:
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
    scripts = tree / "_project/scripts"
    scripts.mkdir(parents=True)
    shutil.copy(UV_LOCK_CHECKER, scripts)
    (tree / "uv.lock").write_text(LOCK.format(version=VERSION).replace("revision = 3", "revision = 2"))
    git(tree, "add", "--", "uv.lock")
    git(tree, "commit", "-q", "-m", "Downgrade lock revision")
    git(tree, "replace", base, "HEAD")
    problems = release_flow.check_uv_lock_revision(tree, release_flow.run_command, base)
    assert any("DOWNGRADE" in problem for problem in problems), problems


@pytest.mark.parametrize(
    "path",
    [
        "scripts/release_flow.py",
        "scripts/update_version.py",
        "scripts/generate_changelog_entry.py",
        "scripts/check_dependency_bounds.py",
        "scripts/check_sqlglot_upstream_freshness.py",
        "scripts/check_sqlglot_advisories.py",
        "scripts/sqlglot_refresh_waiver.json",
        "_project/scripts/check_uv_lock_revision.py",
    ],
)
@pytest.mark.skipif(not SOUNDNESS_PATHS.exists(), reason=RELEASE_TREE_SKIP)
def test_release_enforcement_requires_external_review_for_each_dependency(path: str) -> None:
    spec = importlib.util.spec_from_file_location("release_soundness_paths", SOUNDNESS_PATHS)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    manifest = REPO_ROOT / ".github" / "soundness-paths.txt"
    assert module.Matcher(module.load_rules(manifest)).is_soundness_path(path)


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_make_release_check_refuses_stale_lock_without_modifying_it(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    subprocess.run(["uv", "lock", "--offline"], cwd=tree, check=True, capture_output=True)
    original = (tree / "uv.lock").read_bytes()
    project = tree / "pyproject.toml"
    project.write_text(project.read_text(encoding="utf-8").replace('version = "1.2.3"', 'version = "1.2.4"'))
    result = subprocess.run(
        ["make", "-f", str(REPO_ROOT / "Makefile"), "release-check", "VERSION=1.2.4"],
        cwd=tree,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "lockfile" in result.stderr and "--locked" in result.stderr, result.stdout + result.stderr
    assert (tree / "uv.lock").read_bytes() == original


@pytest.mark.parametrize(
    "version,release_date",
    [
        ("bad-version", None),
        (VERSION, "2026-02-30"),
    ],
)
def test_invalid_preparation_inputs_leave_files_unchanged(tree: Path, version: str, release_date: str | None) -> None:
    write_fragment(tree)
    before = {path: path.read_bytes() for path in tree.rglob("*") if path.is_file() and ".git" not in path.parts}
    assert release_flow.prep(tree, version, release_date, release_flow.run_command) != 0
    assert {path: path.read_bytes() for path in before} == before


def test_missing_preparation_marker_fails_before_any_write(tree: Path) -> None:
    write_fragment(tree)
    (tree / "docs/README.md").unlink()
    before = {path: path.read_bytes() for path in tree.rglob("*") if path.is_file() and ".git" not in path.parts}
    assert release_flow.prep(tree, "1.2.4", None, release_flow.run_command) != 0
    assert {path: path.read_bytes() for path in before} == before


def test_invalid_fragment_aborts_preparation_before_any_marker_or_changelog_write(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_fragment(tree, "feat-good.json")
    bad = write_fragment(tree, "feat-bad.json", {"schema": 1, "entries": [{"category": "added", "text": "short"}]})
    before = {path: path.read_bytes() for path in tree.rglob("*") if path.is_file() and ".git" not in path.parts}

    assert release_flow.prep(tree, "1.2.4", "2026-02-03", release_flow.run_command) != 0

    assert {path: path.read_bytes() for path in before} == before
    captured = capsys.readouterr()
    assert bad.as_posix() in captured.err + captured.out
    assert "release-prep failed at: changelog fragment validation" in captured.err


@pytest.mark.parametrize(
    ("script_name", "label"),
    [
        ("check_uv_lock_revision.py", "uv.lock revision"),
        ("check_dependency_bounds.py", "dependency bounds"),
        ("check_sqlglot_upstream_freshness.py", "sqlglot upstream freshness"),
        ("check_sqlglot_advisories.py", "sqlglot advisories"),
    ],
)
def test_check_fails_when_a_delegated_check_fails(tree: Path, script_name: str, label: str) -> None:
    problems = release_flow.run_checks(tree, VERSION, failing_runner(script_name))

    assert len(problems) == 1
    assert problems[0].startswith(label)


def test_freshness_grace_warning_is_shown_without_failing_the_check(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    warning = "::warning title=SQLGlot upstream freshness grace period::grace period ends 2026-12-07T14:29:07Z"

    def runner(argv, cwd):
        name = Path(argv[1]).name if len(argv) > 1 else ""
        if name == "check_sqlglot_upstream_freshness.py":
            return 0, warning
        return 0, "advisory output" if name == "check_sqlglot_advisories.py" else ""

    assert release_flow.run_checks(tree, VERSION, runner) == []
    err = capsys.readouterr().err
    assert warning in err.splitlines()
    assert "advisory output" not in err


def test_dependency_bounds_check_blocks_on_cap_reached(tree: Path) -> None:
    seen: list[list[str]] = []

    def runner(argv, cwd):
        seen.append(list(argv))
        return 0, ""

    release_flow.run_checks(tree, VERSION, runner)

    bounds = next(argv for argv in seen if Path(argv[1]).name == "check_dependency_bounds.py")
    assert "--fail-on=cap-reached" in bounds


def test_check_rejects_an_invalid_version(tree: Path) -> None:
    assert release_flow.run_checks(tree, "not-a-version", ok_runner)


@pytest.fixture
def trunk_tree(tree: Path) -> Path:
    for name in ("release_releasable.py", "release_artifact_consumer.py"):
        shutil.copy(SCRIPTS / name, tree / "scripts" / name)
    return tree


def test_check_passes_for_a_commit_with_a_successful_trunk_run_and_dist(trunk_tree: Path) -> None:
    history = TrunkHistory()
    history.push("a" * 40)
    problems = release_flow.run_checks(
        trunk_tree, VERSION, ok_runner, releasable_commit="a" * 40, releasable_api=history.api
    )
    assert problems == []


def test_check_fails_for_a_commit_whose_trunk_run_failed_and_names_the_newest_releasable_commit(
    trunk_tree: Path,
) -> None:
    history = TrunkHistory()
    history.push("a" * 40)
    history.push("b" * 40, conclusion="failure")
    problems = release_flow.run_checks(
        trunk_tree, VERSION, ok_runner, releasable_commit="b" * 40, releasable_api=history.api
    )
    assert len(problems) == 1
    assert "b" * 40 in problems[0] and f"newest releasable commit on develop: {'a' * 40}" in problems[0]


def test_check_without_a_releasable_commit_never_calls_the_api(tree: Path) -> None:
    def api(path: str) -> dict:
        raise AssertionError(path)

    assert release_flow.run_checks(tree, VERSION, ok_runner, releasable_api=api) == []


def test_a_github_failure_while_verifying_the_commit_fails_the_check(trunk_tree: Path) -> None:
    def api(path: str) -> dict:
        raise subprocess.CalledProcessError(1, ["gh", "api"])

    problems = release_flow.run_checks(trunk_tree, VERSION, ok_runner, releasable_commit="a" * 40, releasable_api=api)
    assert len(problems) == 1 and "cannot verify" in problems[0]


def test_cli_check_reports_all_problems_and_exits_nonzero(tree: Path) -> None:
    (tree / "README.md").write_text("no marker\n", encoding="utf-8")
    (tree / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "release_flow.py"), "check", "--version", VERSION, "--root", str(tree)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "README.md" in result.stderr
    assert "CHANGELOG.md" in result.stderr


def write_fragment(root: Path, name: str = "feat-fixture.json", data: dict | None = None) -> Path:
    path = root / "changelog.d" / name
    path.parent.mkdir(exist_ok=True)
    payload = (
        data
        if data is not None
        else {"schema": 1, "entries": [{"category": "added", "breaking": False, "text": FRAGMENT_TEXT}]}
    )
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("uv") is None or shutil.which("git") is None, reason="needs uv and git")
@pytest.mark.parametrize("version", ["1.2.3", "1.2.3-rc.1"])
def test_prep_updates_every_marker_and_compiles_the_fragments(tmp_path: Path, version: str) -> None:
    root = write_tree(tmp_path, "1.2.2")
    (root / "CHANGELOG.md").write_text(CHANGELOG.split("## [1.2.3]")[0] + "## [1.2.2] - 2025-12-01\n", encoding="utf-8")
    write_fragment(root)
    write_fragment(root, "chore-fixture.json", {"schema": 1, "internal": "Test scaffolding only."})

    subprocess.run(["uv", "lock", "--offline"], cwd=root, check=True, capture_output=True)
    git(root, "init", "-q")
    git(root, "add", "--all")
    git(root, "commit", "-q", "-m", "feat: add a fixture feature (#7)")
    git(root, "tag", "v1.2.2")
    before = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True).stdout
    assert before == ""

    code = release_flow.prep(root, version, "2026-02-03", release_flow.run_command)

    assert code == 0
    changed = set(
        subprocess.run(
            ["git", "diff", "--name-only"], cwd=root, capture_output=True, text=True, check=True
        ).stdout.split()
    )
    assert changed == {
        "pyproject.toml",
        "uv.lock",
        "CHANGELOG.md",
        "benchbox/__init__.py",
        "README.md",
        "docs/README.md",
        "benchbox/utils/VERSION_MANAGEMENT.md",
        "changelog.d/feat-fixture.json",
        "changelog.d/chore-fixture.json",
        *([release_flow.RELEASE_HISTORY_PATH.as_posix()] if version == "1.2.3" else []),
    }
    assert not list((root / "changelog.d").glob("*.json"))
    assert release_flow.check_version_markers(root, version) == []
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{version}] - 2026-02-03" in changelog
    assert f"- {FRAGMENT_TEXT}" in changelog
    assert "Test scaffolding only" not in changelog
    assert release_flow.check_changelog(root, version) == []


def test_pricing_age_report_marks_tables_the_calculator_withholds_or_soon_will(tmp_path: Path) -> None:
    pricing = tmp_path / "benchbox/core/cost/pricing_data.yaml"
    pricing.parent.mkdir(parents=True)
    pricing.write_text(
        "provenance:\n"
        "  fresh: {retrieved: '2026-12-01'}\n"
        "  near: {retrieved: '2026-10-01'}\n"
        "  boundary: {retrieved: '2026-09-20'}\n"
        "  stale: {retrieved: '2026-09-18'}\n"
        "  unknown: {retrieved: unknown}\n"
        "  unquoted: {retrieved: 2026-12-01}\n",
        encoding="utf-8",
    )

    lines = release_flow.pricing_age_report(tmp_path, date(2026, 12, 19))

    rows = {line.split()[0]: line for line in lines}
    assert rows["fresh"].endswith("18 days")
    assert rows["near"].endswith("79 days  NEAR LIMIT (11 days left)")
    assert rows["boundary"].endswith("90 days  NEAR LIMIT (0 days left)")
    assert rows["stale"].endswith("92 days  PAST LIMIT")
    assert rows["unknown"].endswith("UNKNOWN")
    assert rows["unquoted"].endswith("UNKNOWN")


def test_prep_stops_at_the_first_failing_step(tree: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv, cwd):
        calls.append(list(argv))
        if Path(argv[1]).name == "generate_changelog_entry.py":
            return 0, ""
        return 3, "boom"

    assert release_flow.prep(tree, VERSION, None, runner) == 3
    assert len(calls) == 2
    assert Path(calls[0][1]).name == "generate_changelog_entry.py"
    assert "--dry-run" in calls[0]
    assert Path(calls[1][1]).name == "update_version.py"


def test_prep_validates_fragments_first_and_compiles_them_last(tree: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv, cwd):
        calls.append(list(argv))
        return 0, ""

    assert release_flow.prep(tree, VERSION, "2026-02-03", runner) == 0

    scripts = [Path(argv[1]).name if argv[0] != "uv" else "uv" for argv in calls]
    assert scripts == [
        "generate_changelog_entry.py",
        "update_version.py",
        "update_version.py",
        "uv",
        "generate_changelog_entry.py",
    ]
    validate, compile_ = calls[0], calls[-1]
    assert "--dry-run" in validate
    assert "--dry-run" not in compile_
    for argv in (validate, compile_):
        assert "--compile-fragments" in argv
        assert argv[argv.index("--version") + 1] == VERSION
        assert argv[argv.index("--release-date") + 1] == "2026-02-03"
        assert "--since-ref" not in argv


def write_subproject_lock(root: Path, project: str, text: str) -> None:
    (root / project).mkdir(parents=True)
    (root / project / "uv.lock").write_text(text, encoding="utf-8")


def test_prep_relocks_every_subproject_lock_that_records_benchbox(tree: Path) -> None:
    write_subproject_lock(tree, "_project/sql-translation-ml", LOCK.format(version="1.2.2"))
    write_subproject_lock(tree, "_project/unrelated", 'version = 1\n\n[[package]]\nname = "other"\nversion = "1"\n')
    calls: list[list[str]] = []

    def runner(argv, cwd):
        calls.append(list(argv))
        return 0, ""

    assert release_flow.prep(tree, VERSION, None, runner) == 0
    uv_calls = [argv for argv in calls if argv[0] == "uv"]
    assert uv_calls == [["uv", "lock"], ["uv", "lock", "--project", "_project/sql-translation-ml"]]
    assert calls.index(uv_calls[-1]) == len(calls) - 2


def test_check_names_a_stale_subproject_lock(tree: Path) -> None:
    write_subproject_lock(tree, "_project/sql-translation-ml", LOCK.format(version="1.2.2"))
    write_subproject_lock(tree, "_project/unrelated", 'version = 1\n\n[[package]]\nname = "other"\nversion = "1"\n')

    problems = release_flow.check_version_markers(tree, VERSION)
    assert problems == [
        "_project/sql-translation-ml/uv.lock: benchbox 1.2.2 != 1.2.3; "
        "run `uv lock --project _project/sql-translation-ml`"
    ]

    (tree / "_project/sql-translation-ml/uv.lock").write_text(LOCK.format(version=VERSION), encoding="utf-8")
    assert release_flow.check_version_markers(tree, VERSION) == []


NEW_VERSION = "1.2.4"


def test_prep_records_the_changelog_release_date_once(tree: Path) -> None:
    write_fragment(tree)
    history = tree / release_flow.RELEASE_HISTORY_PATH
    expected = RELEASE_HISTORY.replace('"1.2.2"),\n', '"1.2.2"),\n    (date(2026, 2, 3), "1.2.4"),\n')

    assert release_flow.prep(tree, NEW_VERSION, "2026-02-03", real_changelog_runner([])) == 0
    assert history.read_text(encoding="utf-8") == expected

    assert release_flow.prep(tree, NEW_VERSION, "2026-03-04", real_changelog_runner([])) == 0
    assert history.read_text(encoding="utf-8") == expected


def test_prep_keeps_release_dates_in_date_order(tree: Path) -> None:
    changelog = tree / "CHANGELOG.md"
    changelog.write_text(CHANGELOG.replace("[1.2.3] - 2026-01-01", "[1.2.3] - 2025-11-01"), encoding="utf-8")

    assert release_flow.prep(tree, VERSION, None, ok_runner) == 0

    history = (tree / release_flow.RELEASE_HISTORY_PATH).read_text(encoding="utf-8")
    assert history.index('"1.2.3"') < history.index('"1.2.2"')


def test_prep_refuses_to_finish_without_a_release_date(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    changelog = tree / "CHANGELOG.md"
    changelog.write_text(CHANGELOG.replace("[1.2.3] - 2026-01-01", "[1.2.3] - Unreleased"), encoding="utf-8")

    assert release_flow.prep(tree, VERSION, None, ok_runner) == 1

    assert "release date" in capsys.readouterr().err
    assert (tree / release_flow.RELEASE_HISTORY_PATH).read_text(encoding="utf-8") == RELEASE_HISTORY


@pytest.mark.parametrize("version", ["1.2.4rc1", "1.2.4.dev1", "1.2.3.post1"])
def test_prep_records_no_release_date_for_a_version_that_is_not_final(tree: Path, version: str) -> None:
    assert release_flow.prep(tree, version, None, ok_runner) == 0
    assert (tree / release_flow.RELEASE_HISTORY_PATH).read_text(encoding="utf-8") == RELEASE_HISTORY


def write_overflowing_fragments(root: Path) -> tuple[int, list[str]]:
    limit = release_flow._load_script("generate_changelog_entry", root).MAX_CURATED_BULLETS
    texts = [f"Distinct user visible capability number {n} ships." for n in range(limit)]
    for index in range(0, limit, 5):
        entries = [{"category": "added", "breaking": False, "text": text} for text in texts[index : index + 5]]
        write_fragment(root, f"feat-batch-{index}.json", {"schema": 1, "entries": entries})
    return limit, texts


def real_changelog_runner(calls: list[list[str]]):
    def runner(argv, cwd):
        calls.append(list(argv))
        if argv[0] == "uv":
            return 0, ""
        return release_flow.run_command(argv, cwd)

    return runner


@pytest.mark.parametrize("pending_fragment", [False, True])
@pytest.mark.parametrize(("heading", "link"), [("1.2.3rc1", None), (None, "1.2.3rc1"), ("1.2.3a1", "1.2.3b1")])
def test_release_prep_rerun_refuses_to_change_a_changelog_with_prerelease_remnants(
    tree: Path, capsys: pytest.CaptureFixture[str], pending_fragment: bool, heading: str | None, link: str | None
) -> None:
    changelog = tree / "CHANGELOG.md"
    text = with_prerelease_remnants(CHANGELOG, heading, link)
    changelog.write_text(text, encoding="utf-8")
    fragment = write_fragment(tree) if pending_fragment else None
    original_fragment = fragment.read_bytes() if fragment else None
    calls: list[list[str]] = []

    assert release_flow.prep(tree, VERSION, None, real_changelog_runner(calls)) != 0

    output = capsys.readouterr().out
    if heading:
        assert f"heading [{heading}]" in output
    if link:
        assert f"compare link [{link}]" in output
    assert len(calls) == 1 and "--dry-run" in calls[0]
    assert changelog.read_text(encoding="utf-8") == text
    if fragment:
        assert fragment.read_bytes() == original_fragment


def test_first_final_prep_rejects_a_link_only_remnant_before_consuming_fragments(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changelog = tree / "CHANGELOG.md"
    text = with_prerelease_remnants(CHANGELOG, None, "1.2.4rc1")
    changelog.write_text(text, encoding="utf-8")
    fragment = write_fragment(tree)

    assert release_flow.prep(tree, "1.2.4", None, real_changelog_runner([])) != 0
    assert "compare link [1.2.4rc1]" in capsys.readouterr().out
    assert fragment.is_file()
    assert changelog.read_text(encoding="utf-8") == text


def curated_body(count: int) -> str:
    bullets = "\n".join(f"- **Capability {n}.** Short curated note {n}." for n in range(count))
    return f"### Added\n\n{bullets}\n"


def test_prep_over_limit_without_section_file_fails_and_writes_a_draft_outside_the_repo(
    tree: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp_dir = tmp_path_factory.mktemp("draft-tmp")
    monkeypatch.setenv("TMPDIR", str(temp_dir))
    limit, texts = write_overflowing_fragments(tree)
    write_fragment(
        tree,
        "feat-one-more.json",
        {
            "schema": 1,
            "entries": [
                {"category": "added", "breaking": False, "text": "Distinct user visible capability number extra ships."}
            ],
        },
    )
    changelog_before = (tree / "CHANGELOG.md").read_bytes()
    pyproject_before = (tree / "pyproject.toml").read_bytes()
    calls: list[list[str]] = []

    result = release_flow.prep(tree, NEW_VERSION, "2026-02-03", real_changelog_runner(calls))

    assert result != 0
    assert len(calls) == 1
    assert (tree / "CHANGELOG.md").read_bytes() == changelog_before
    assert (tree / "pyproject.toml").read_bytes() == pyproject_before
    assert len(list((tree / "changelog.d").glob("*.json"))) == limit // 5 + 1
    draft = temp_dir / f"benchbox-{NEW_VERSION}-changelog-draft.md"
    assert tree not in draft.parents
    draft_text = draft.read_text(encoding="utf-8")
    assert all(text in draft_text for text in texts)
    assert "number extra ships" in draft_text
    assert not draft_text.lstrip().startswith("## ")
    assert (temp_dir / f"benchbox-{NEW_VERSION}-changelog-worksheet.txt").is_file()


def test_prep_over_limit_message_names_count_limit_and_section_file(
    tree: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path_factory.mktemp("draft-tmp")))
    limit, _texts = write_overflowing_fragments(tree)
    write_fragment(
        tree,
        "feat-one-more.json",
        {
            "schema": 1,
            "entries": [
                {"category": "added", "breaking": False, "text": "Distinct user visible capability number extra ships."}
            ],
        },
    )

    assert release_flow.prep(tree, NEW_VERSION, None, real_changelog_runner([])) != 0

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert f"{limit + 1} bullets" in output
    assert f"{limit}-bullet limit" in output
    assert "SECTION_FILE" in output
    assert "changelog.d/" not in output.split("Error:")[-1]


def test_prep_with_section_file_uses_it_when_the_draft_is_over_the_limit(tree: Path, tmp_path: Path) -> None:
    limit, _texts = write_overflowing_fragments(tree)
    section = tmp_path / "curated.md"
    section.write_text(curated_body(5), encoding="utf-8")
    calls: list[list[str]] = []

    assert release_flow.prep(tree, NEW_VERSION, "2026-02-03", real_changelog_runner(calls), section) == 0

    changelog = (tree / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [1.2.4] - 2026-02-03" in changelog
    assert curated_body(5).strip() in changelog
    assert "number 0 ships" not in changelog
    assert "[1.2.4]: " in changelog
    assert list((tree / "changelog.d").glob("*.json")) == []
    assert f'version = "{NEW_VERSION}"' in (tree / "pyproject.toml").read_text(encoding="utf-8")
    assert limit > 5


def test_prep_refuses_a_curated_section_file_that_breaks_the_limits(tree: Path, tmp_path: Path) -> None:
    limit, _texts = write_overflowing_fragments(tree)
    section = tmp_path / "curated.md"
    section.write_text(curated_body(limit + 1), encoding="utf-8")
    changelog_before = (tree / "CHANGELOG.md").read_bytes()
    pyproject_before = (tree / "pyproject.toml").read_bytes()
    calls: list[list[str]] = []

    assert release_flow.prep(tree, NEW_VERSION, "2026-02-03", real_changelog_runner(calls), section) != 0

    assert len(calls) == 1
    assert (tree / "CHANGELOG.md").read_bytes() == changelog_before
    assert (tree / "pyproject.toml").read_bytes() == pyproject_before
    assert len(list((tree / "changelog.d").glob("*.json"))) == limit // 5


def test_pre_tag_check_fails_while_any_fragment_is_pending(tree: Path) -> None:
    assert release_flow.run_checks(tree, VERSION, ok_runner, pre_tag=True) == []
    write_fragment(tree, "feat-pending.json")
    write_fragment(tree, "chore-pending.json", {"schema": 1, "internal": "Test scaffolding only."})

    assert release_flow.run_checks(tree, VERSION, ok_runner) == []
    problems = release_flow.run_checks(tree, VERSION, ok_runner, pre_tag=True)
    assert len(problems) == 1
    assert "changelog.d" in problems[0]
    assert "chore-pending.json" in problems[0]
    assert "feat-pending.json" in problems[0]


def test_cli_pre_tag_flag_reaches_the_pending_fragment_check(tree: Path) -> None:
    write_fragment(tree)

    def check(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "release_flow.py"),
                "check",
                "--version",
                VERSION,
                "--root",
                str(tree),
                "--skip-upstream-freshness",
                *extra,
            ],
            capture_output=True,
            text=True,
        )

    assert "changelog.d:" not in check().stderr
    pre_tag = check("--pre-tag")
    assert pre_tag.returncode == 1
    assert "changelog.d: 1 fragment(s) still pending" in pre_tag.stderr


@pytest.fixture
def candidate_tree(tmp_path: Path) -> tuple[Path, str]:
    root = write_tree(tmp_path)
    git(root, "init", "-q")
    paths = [str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and ".git" not in path.parts]
    git(root, "add", "--", *paths)
    git(root, "commit", "-q", "-m", "Initial release contents")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    return root, base


def test_candidate_selection_ignores_titled_footer_definitions_in_the_freshness_signature(
    candidate_tree: tuple[Path, str],
) -> None:
    root, base = candidate_tree
    text = CHANGELOG.split("## [1.2.2]", 1)[0] + f"[1.2.3]: {COMPARE}v1.2.2...v1.2.3\n"
    (root / "CHANGELOG.md").write_text(text, encoding="utf-8")
    git(root, "add", "CHANGELOG.md")
    git(root, "commit", "-m", "Remove older release section")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, encoding="utf-8").strip()
    (root / "CHANGELOG.md").write_text(text + '\n[1.2.3rc1]: <https://example.invalid> "Candidate"\n', encoding="utf-8")

    assert release_flow.select_candidate(root, base) == (True, VERSION, False, False)


def test_candidate_selection_preserves_blank_lines_that_count_toward_curation(
    candidate_tree: tuple[Path, str],
) -> None:
    root, base = candidate_tree
    notes = CHANGELOG.replace("## [1.2.2]", "\n" * 161 + "## [1.2.2]")
    (root / "CHANGELOG.md").write_text(notes, encoding="utf-8")

    assert release_flow.select_candidate(root, base) == (True, VERSION, True, False)
    assert any("160" in problem for problem in release_flow.run_checks(root, VERSION, ok_runner))


@pytest.mark.parametrize("final_is_last_section", [False, True])
def test_candidate_selection_checks_footer_only_prerelease_remnants(
    candidate_tree: tuple[Path, str], final_is_last_section: bool
) -> None:
    root, base = candidate_tree
    text = (
        CHANGELOG.split("## [1.2.2]", 1)[0] + f"[1.2.3]: {COMPARE}v1.2.2...v1.2.3\n"
        if final_is_last_section
        else CHANGELOG
    )
    changelog = root / "CHANGELOG.md"
    if final_is_last_section:
        changelog.write_text(text, encoding="utf-8")
        git(root, "add", "CHANGELOG.md")
        git(root, "commit", "-m", "Remove older release section")
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, encoding="utf-8").strip()
    changelog.write_text(with_prerelease_remnants(text, None, "1.2.3rc1"), encoding="utf-8")
    git(root, "add", "CHANGELOG.md")
    git(root, "commit", "-m", "Add a stale compare link")

    assert release_flow.select_candidate(root, base) == (True, VERSION, False, False)


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "benchbox/__init__.py",
        "uv.lock",
        "README.md",
        "docs/README.md",
        "benchbox/utils/VERSION_MANAGEMENT.md",
    ],
)
def test_candidate_selection_catches_each_split_version_bump(candidate_tree: tuple[Path, str], path: str) -> None:
    root, base = candidate_tree
    file = root / path
    file.write_text(file.read_text(encoding="utf-8").replace(VERSION, "1.2.4"))
    selected, _version, freshness_required, identity_changed = release_flow.select_candidate(root, base)
    assert selected
    assert freshness_required
    assert identity_changed
    assert release_flow.run_checks(root, _version, ok_runner, baseline_ref=base)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("CHANGELOG.md", "A hand-curated entry", "Updated release note"),
        ("uv.lock", "revision = 3", "revision = 2"),
        ("uv.lock", "version = 1\n", "version = 2\n"),
    ],
)
def test_candidate_selection_catches_release_section_and_lock_schema(
    candidate_tree: tuple[Path, str],
    path: str,
    old: str,
    new: str,
) -> None:
    root, base = candidate_tree
    file = root / path
    file.write_text(file.read_text(encoding="utf-8").replace(old, new))
    assert release_flow.select_candidate(root, base)[0]


def test_candidate_selection_preserves_ordinary_prose_dependency_and_source_edits(
    candidate_tree: tuple[Path, str],
) -> None:
    root, base = candidate_tree
    readme = root / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8") + "\nInstallation instructions improved.\n")
    project = root / "pyproject.toml"
    project.write_text(
        project.read_text(encoding="utf-8").replace("[tool.ruff]", 'dependencies = ["packaging>=24"]\n\n[tool.ruff]')
    )
    (root / "benchbox/new_module.py").write_text('"""Ordinary module."""\n')
    changelog = root / "CHANGELOG.md"
    changelog.write_text(changelog.read_text(encoding="utf-8").replace("Earlier entry.", "Clarified older entry."))
    assert release_flow.select_candidate(root, base) == (False, VERSION, False, False)


@pytest.mark.parametrize(
    "path",
    [
        "scripts/release_flow.py",
        "scripts/changelog_fragments.py",
        "scripts/check_dependency_bounds.py",
        ".github/workflows/ci.yml",
        "Makefile",
        "make/build.mk",
        "make/quality.mk",
    ],
)
def test_candidate_selection_includes_committed_enforcement_changes(
    candidate_tree: tuple[Path, str], path: str
) -> None:
    root, base = candidate_tree
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        file.read_text(encoding="utf-8") + "\n# Updated enforcement.\n" if file.exists() else "# Updated enforcement.\n"
    )
    git(root, "add", "--", path)
    git(root, "commit", "-q", "-m", "Update release enforcement")
    assert release_flow.select_candidate(root, base) == (True, VERSION, False, False)


@pytest.mark.parametrize(
    "path",
    [
        "scripts/check_sqlglot_upstream_freshness.py",
        "scripts/check_sqlglot_advisories.py",
        "scripts/sqlglot_refresh_waiver.json",
        "benchbox/_vendor/sqlglot.json",
    ],
)
def test_candidate_selection_requires_freshness_when_the_gate_itself_changes(
    candidate_tree: tuple[Path, str], path: str
) -> None:
    root, base = candidate_tree
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(file.read_text(encoding="utf-8") + "\n" if file.exists() else "\n")
    git(root, "add", "--", path)
    git(root, "commit", "-q", "-m", "Update freshness gate")
    assert release_flow.select_candidate(root, base) == (True, VERSION, True, False)


@pytest.mark.parametrize(
    ("required", "identity", "expected_skip", "expected_pre_tag"),
    [
        ("true", "true", "", "1"),
        ("false", "false", "SKIP_UPSTREAM_FRESHNESS=1", ""),
        ("true", "false", "", ""),
        ("", "", "SKIP_UPSTREAM_FRESHNESS=1", ""),
    ],
)
def test_ci_release_check_step_passes_skip_and_pre_tag_from_the_selection_outputs(
    tmp_path: Path, required: str, identity: str, expected_skip: str, expected_pre_tag: str
) -> None:
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    check = next(step for step in workflow["jobs"]["ci-paths"]["steps"] if step.get("name") == "Check release content")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "make"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CALLS"\n')
    fake.chmod(0o755)
    calls = tmp_path / "calls.txt"
    env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CALLS": str(calls),
        "RELEASE_VERSION": VERSION,
        "EVENT_BASE_SHA": "a" * 40,
        "UPSTREAM_FRESHNESS_REQUIRED": required,
        "RELEASE_IDENTITY_CHANGED": identity,
    }
    step_script = tmp_path / "step.sh"
    step_script.write_text(check["run"])
    subprocess.run(["sh", "-c", '. "$1"', "sh", str(step_script)], env=env, check=True)
    args = calls.read_text(encoding="utf-8").split()
    assert args[0] == "release-check"
    assert [a for a in args if a.startswith("SKIP_UPSTREAM_FRESHNESS=")] == [
        expected_skip or "SKIP_UPSTREAM_FRESHNESS="
    ]
    assert [a for a in args if a.startswith("RELEASE_PRE_TAG=")] == [f"RELEASE_PRE_TAG={expected_pre_tag}"]


@pytest.mark.parametrize("base", ["HEAD", "", "0" * 40])
def test_candidate_selection_rejects_missing_or_moving_baseline(candidate_tree: tuple[Path, str], base: str) -> None:
    with pytest.raises(ValueError, match="event base"):
        release_flow.select_candidate(candidate_tree[0], base)


def test_candidate_selection_rejects_missing_baseline_contents(candidate_tree: tuple[Path, str]) -> None:
    root, _base = candidate_tree
    git(root, "rm", "--", "README.md")
    git(root, "commit", "-q", "-m", "Remove baseline marker")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    (root / "README.md").write_text(f"Current release: v{VERSION}.\n")
    with pytest.raises(ValueError, match="baseline README"):
        release_flow.select_candidate(root, base)


def test_candidate_selection_cli_is_stdlib_only_and_preserves_lock(
    candidate_tree: tuple[Path, str], tmp_path: Path
) -> None:
    root, base = candidate_tree
    original = (root / "uv.lock").read_bytes()
    output = tmp_path / "output.txt"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(Path(root).resolve() / "scripts/release_flow.py"),
            "select",
            "--base-sha",
            base,
            "--github-output",
            str(output),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        output.read_text(encoding="utf-8")
        == f"release-check-needed=false\nrelease-version={VERSION}\nupstream-freshness-required=false\nrelease-identity-changed=false\n"
    )
    assert (root / "uv.lock").read_bytes() == original


def test_candidate_check_is_required_on_pull_requests() -> None:
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    classifier = workflow["jobs"]["ci-paths"]
    assert "if" not in classifier
    steps = classifier["steps"]
    selection = next(step for step in steps if step.get("id") == "release")
    assert selection["env"]["EVENT_BASE_SHA"] == "${{ steps.merge-base.outputs.sha }}"
    assert 'git fetch --no-tags origin "$EVENT_BASE_SHA"' in selection["run"]
    check = next(step for step in steps if step.get("name") == "Check release content")
    assert check["if"] == "steps.release.outputs.release-check-needed == 'true'"
    assert check["env"]["UPSTREAM_FRESHNESS_REQUIRED"] == "${{ steps.release.outputs.upstream-freshness-required }}"
    assert 'SKIP_UPSTREAM_FRESHNESS="$skip"' in check["run"]
    assert check["env"]["RELEASE_IDENTITY_CHANGED"] == "${{ steps.release.outputs.release-identity-changed }}"
    assert 'RELEASE_PRE_TAG="$pre_tag"' in check["run"]
    assert 'if [ "$RELEASE_IDENTITY_CHANGED" = "true" ]; then pre_tag=1; fi' in check["run"]
    assert 'if [ "$UPSTREAM_FRESHNESS_REQUIRED" != "true" ]; then skip=1; fi' in check["run"]
    core = workflow["jobs"]["core"]
    assert "ci-paths" in core["needs"]
    aggregate = next(step for step in core["steps"] if step.get("id") == "aggregate")
    assert "--always ci-paths" in aggregate["run"]


def test_make_targets_exist() -> None:
    def dry_run(target: str, version: str = VERSION) -> str:
        return subprocess.run(
            ["make", "-n", target, f"VERSION={version}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    assert "release_flow.py check --version" in dry_run("release-check")
    assert "--skip-upstream-freshness" not in dry_run("release-check")
    skipped = subprocess.run(
        ["make", "-n", "release-check", f"VERSION={VERSION}", "SKIP_UPSTREAM_FRESHNESS=1"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "--skip-upstream-freshness" in skipped
    assert "release_flow.py prep --version" in dry_run("release-prep")
    assert "--pre-tag" not in dry_run("release-check")
    assert (
        "--pre-tag"
        in subprocess.run(
            ["make", "-n", "release-check", f"VERSION={VERSION}", "RELEASE_PRE_TAG=1"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert "--since-ref" not in dry_run("release-prep")


def test_release_v2_tag_time_release_check_confirms_the_tagged_tree_has_no_fragments() -> None:
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/release-v2.yml").read_text(encoding="utf-8"))
    checks = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "make release-check" in step.get("run", "")
    ]
    assert len(checks) == 1
    assert 'make release-check VERSION="$version" RELEASE_PRE_TAG=1' in checks[0]["run"]


def test_selection_reports_release_identity_separately_from_enforcement_changes(
    candidate_tree: tuple[Path, str],
) -> None:
    root, base = candidate_tree
    changelog = root / "CHANGELOG.md"
    changelog.write_text(changelog.read_text(encoding="utf-8").replace("A hand-curated entry", "A changed entry"))
    assert release_flow.select_candidate(root, base) == (True, VERSION, True, False)
    git(root, "checkout", "-q", "--", "CHANGELOG.md")
    lock = root / "uv.lock"
    lock.write_text(lock.read_text(encoding="utf-8").replace("revision = 3", "revision = 2"))
    assert release_flow.select_candidate(root, base) == (True, VERSION, True, False)
    git(root, "checkout", "-q", "--", "uv.lock")

    enforcement = root / "scripts" / "changelog_fragments.py"
    enforcement.write_text("# Updated enforcement.\n")
    git(root, "add", "--", "scripts/changelog_fragments.py")
    git(root, "commit", "-q", "-m", "Update fragment enforcement")
    assert release_flow.select_candidate(root, base) == (True, VERSION, False, False)


FRAGMENT_TEXT = "Prep compiles fragment entries into the dated section of the changelog."


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    ("version", "expected"),
    [("0.5.1", "refs/tags/v0.5.0"), ("0.6.1", "refs/tags/v0.6.0"), ("0.7.0", "refs/tags/v0.6.1"), ("0.4.0", None)],
)
def test_the_lock_baseline_is_the_newest_older_final_tag_even_when_newer_minors_exist(
    tmp_path: Path, version: str, expected: str | None
) -> None:
    git(tmp_path, "init", "-q", "-b", "develop")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "Fixture")
    for tag in ("v0.5.0", "v0.5.0rc1", "v0.6.0", "v0.6.1"):
        git(tmp_path, "tag", "-a", tag, "-m", tag)

    assert release_flow.latest_release_tag(tmp_path, before_version=version) == expected
