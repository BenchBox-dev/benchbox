#!/usr/bin/env python3

from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path

CLI_DESCRIPTION = (
    "Prepare and verify a release as an ordinary pull request on ``develop``.\n"
    "\n"
    "Two subcommands, exposed as ``make release-prep`` and ``make release-check``:\n"
    "\n"
    "``prep --version X.Y.Z``\n"
    "    Bumps every version marker (``benchbox/__init__.py``, ``pyproject.toml``\n"
    "    and the documentation release markers) with\n"
    "    ``scripts/update_version.py``, refreshes ``uv.lock`` with ``uv lock``, and\n"
    "    compiles the ``changelog.d`` fragments into the dated ``CHANGELOG.md``\n"
    "    section with ``scripts/generate_changelog_entry.py --compile-fragments``.\n"
    "    A final release is then recorded in ``RELEASE_DATES``\n"
    "    (``benchbox/core/results/release_history.py``) under the date of that\n"
    "    section, and prep fails if the section has no date.\n"
    "    Fragments are validated before anything is written. The result is one\n"
    "    normal PR diff.\n"
    "\n"
    "``check --version X.Y.Z``\n"
    "    Verifies the complete pre-tag state and exits non-zero with every problem\n"
    "    found:\n"
    "\n"
    "    * ``pyproject.toml``, ``benchbox/__init__.py``, the documentation release\n"
    "      markers and the ``uv.lock`` package entry all\n"
    "      carry the requested version;\n"
    "    * ``CHANGELOG.md`` has a dated, curated section for the version;\n"
    "    * the ``uv.lock`` schema revision has not been downgraded;\n"
    "    * no capped dependency has reached its upper bound.\n"
    "\n"
    "    ``check --pre-tag`` additionally fails while any ``changelog.d/*.json``\n"
    "    fragment is still pending, which keeps a release preparation change from\n"
    "    merging with uncompiled fragments and confirms a tagged tree carries none.\n"
    "\n"
    "    ``check --releasable-commit SHA`` additionally fails unless SHA has a\n"
    "    successful ``trunk.yml`` push run on ``develop`` with its dist artifact,\n"
    "    and then names the newest develop commit that does.\n"
    "\n"
    "    ``check`` is meant to run on a clean checkout, locally and in CI, so a tag\n"
    "    is only cut from a tree that already passed it.\n"
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SUBPROJECT_LOCK_GLOB = "_project/*/uv.lock"
RELEASE_HISTORY_PATH = Path("benchbox/core/results/release_history.py")
_RELEASE_DATES_RE = re.compile(r"^RELEASE_DATES\b[^\n]*\(\n(?P<rows>.*?)^\)\n", re.MULTILINE | re.DOTALL)
_RELEASE_ROW_RE = re.compile(
    r'^ +\(date\((?P<year>\d+), (?P<month>\d+), (?P<day>\d+)\), "(?P<version>[^"]+)"\),\n', re.MULTILINE
)

Runner = Callable[[Sequence[str], Path], tuple[int, str]]

_RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
_SCHEMA_POLICY = Path("benchbox/core/results/schema_policy.py")
_PUBLISHED_RESULT_SCHEMAS = {"0.6.0": "2.14"}
_CURRENT_SCHEMA_RE = re.compile(r'^CURRENT_SCHEMA_VERSION\s*=\s*"(?P<version>\d+\.\d+)"', re.MULTILINE)
_NOTES_SCHEMA_RE = re.compile(r"(?<!from )\bschema (?:version )?(?P<version>\d+\.\d+)\b", re.IGNORECASE)
_PRICING_DATA = Path("benchbox/core/cost/pricing_data.yaml")
PRICING_STALE_AFTER_DAYS = 90
PRICING_NOTICE_DAYS = 30


def _load_script(name: str, root: Path):
    path = root / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_release_flow_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_command(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
    result = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
    return result.returncode, (result.stdout + result.stderr).strip()


def normalize_version(value: str) -> str | None:
    from packaging.version import InvalidVersion, Version

    try:
        return str(Version(value))
    except InvalidVersion:
        return None


def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return {}


def _pyproject_version(root: Path) -> str | None:
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    project = _load_toml(path).get("project", {})
    version = project.get("version")
    return version if isinstance(version, str) else None


def _init_version(root: Path) -> str | None:
    path = root / "benchbox" / "__init__.py"
    if not path.is_file():
        return None
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', path.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def _lock_file_version(path: Path) -> str | None:
    if not path.is_file():
        return None
    for package in _load_toml(path).get("package", []):
        if package.get("name") == "benchbox":
            version = package.get("version")
            return version if isinstance(version, str) else None
    return None


def subproject_locks(root: Path) -> list[Path]:
    return [path for path in sorted(root.glob(SUBPROJECT_LOCK_GLOB)) if _lock_file_version(path) is not None]


def _lock_version(root: Path) -> str | None:
    return _lock_file_version(root / "uv.lock")


def check_version_markers(root: Path, version: str) -> list[str]:
    update_version = _load_script("update_version", root)
    problems: list[str] = []

    def expect(label: str, found: str | None) -> None:
        if found is None:
            problems.append(f"{label}: no version marker found (expected {version})")
        elif found != version:
            problems.append(f"{label}: {found} != {version}")

    expect("pyproject.toml", _pyproject_version(root))
    expect("benchbox/__init__.py", _init_version(root))

    for doc in update_version.DOCUMENTATION_PATHS:
        path = root / doc
        found = None
        if path.is_file():
            match = update_version.DOC_RELEASE_PATTERN.search(path.read_text(encoding="utf-8"))
            found = match.group("version").rstrip(".") if match else None
        expect(doc.as_posix(), found)

    lock_version = _lock_version(root)
    expected_lock = normalize_version(version)
    if lock_version is None:
        problems.append(f"uv.lock: no benchbox package entry found (expected {version})")
    elif normalize_version(lock_version) != expected_lock:
        problems.append(f"uv.lock: benchbox {lock_version} != {version}; run `uv lock`")
    for lock in subproject_locks(root):
        relative = lock.relative_to(root).as_posix()
        found = _lock_file_version(lock)
        if found is not None and normalize_version(found) != expected_lock:
            problems.append(
                f"{relative}: benchbox {found} != {version}; run `uv lock --project {lock.parent.relative_to(root).as_posix()}`"
            )
    return problems


def check_changelog(root: Path, version: str, *, pre_tag: bool = False) -> list[str]:
    changelog = _load_script("generate_changelog_entry", root)
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return ["CHANGELOG.md: file not found"]
    text = path.read_text(encoding="utf-8")
    problems = changelog.changelog_problems(text, version)
    header = re.search(rf"^## \[{re.escape(version)}\] - (.*)$", text, re.MULTILINE)
    if header is None:
        problems.insert(0, f"no '## [{version}] - <date>' section")
    else:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", header[1]):
                raise ValueError("missing ISO date")
            date.fromisoformat(header[1])
        except ValueError:
            problems.append("release date must be a valid YYYY-MM-DD date")
        else:
            _ok, curation_problems = changelog.check_changelog_curation(root, version)
            problems += curation_problems
            problems += check_changelog_schema_version(root, version, changelog, pre_tag=pre_tag)
    return [f"CHANGELOG.md [{version}]: {problem}" for problem in problems]


def check_changelog_schema_version(root: Path, version: str, changelog, *, pre_tag: bool = False) -> list[str]:
    policy = root / _SCHEMA_POLICY
    if not policy.is_file():
        return [f"{_SCHEMA_POLICY}: file not found"]
    current = _CURRENT_SCHEMA_RE.search(policy.read_text(encoding="utf-8"))
    if current is None:
        return [f"{_SCHEMA_POLICY}: CURRENT_SCHEMA_VERSION not found"]
    body = changelog.section_body((root / "CHANGELOG.md").read_text(encoding="utf-8"), version) or ""
    named = {m["version"] for m in _NOTES_SCHEMA_RE.finditer(body)}
    writer = current["version"]
    published = _PUBLISHED_RESULT_SCHEMAS.get(version)
    if published is None or pre_tag or published == writer:
        return [
            f"names result schema {found} but CURRENT_SCHEMA_VERSION is {writer}" for found in sorted(named - {writer})
        ]
    problems = []
    if named != {published}:
        problems.append(f"published notes must name result schema {published}")
    fragments = _load_script("changelog_fragments", root)
    pending, errors = fragments.collect_fragments(fragments.fragment_files(root / "changelog.d"))
    problems.extend(errors)
    pending_versions = {m["version"] for m in _NOTES_SCHEMA_RE.finditer(fragments.render(pending))}
    if pending_versions != {writer}:
        problems.append(f"pending release notes must name result schema {writer}")
    return problems


def check_no_pending_fragments(root: Path) -> list[str]:
    directory = root / "changelog.d"
    pending = sorted(directory.glob("*.json")) if directory.is_dir() else []
    if not pending:
        return []
    names = ", ".join(path.name for path in pending)
    return [f"changelog.d: {len(pending)} fragment(s) still pending ({names}); run `make release-prep` to compile them"]


def _delegated(label: str, argv: Sequence[str], root: Path, runner: Runner, *, forward: bool = False) -> list[str]:
    returncode, output = runner(argv, root)
    if returncode == 0:
        if forward and output:
            print(output, file=sys.stderr)
        return []
    tail = "\n".join(output.splitlines()[-15:])
    return [f"{label}: `{' '.join(argv)}` exited {returncode}" + (f"\n{tail}" if tail else "")]


def check_uv_lock_revision(root: Path, runner: Runner, baseline_ref: str | None) -> list[str]:
    if baseline_ref is None:
        return ["uv.lock revision: no prior final release tag; provide --baseline-ref"]
    code, commit = run_command(
        ["git", "--no-replace-objects", "rev-parse", "--verify", f"{baseline_ref}^{{commit}}"], root
    )
    if code != 0 or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        return [f"uv.lock revision: baseline {baseline_ref!r} cannot be resolved to a commit"]
    script = root / "_project" / "scripts" / "check_uv_lock_revision.py"
    return _delegated("uv.lock revision", [sys.executable, str(script), "--baseline-ref", commit], root, runner)


def check_dependency_bounds(root: Path, runner: Runner) -> list[str]:
    script = root / "scripts" / "check_dependency_bounds.py"
    return _delegated("dependency bounds", [sys.executable, str(script), "--fail-on=cap-reached"], root, runner)


def check_tpcdi_digests(root: Path, runner: Runner) -> list[str]:
    script = root / "scripts" / "publication" / "check_tpcdi_digest_acceptance.py"
    return _delegated("TPC-DI ETL digests", [sys.executable, str(script), "--release"], root, runner)


def check_sqlglot_upstream_freshness(root: Path, runner: Runner, line: str | None = None) -> list[str]:
    script = root / "scripts" / "check_sqlglot_upstream_freshness.py"
    command = [sys.executable, str(script), "--root", str(root), *(["--line", line] if line else [])]
    return _delegated("sqlglot upstream freshness", command, root, runner, forward=True)


def check_sqlglot_advisories(root: Path, runner: Runner) -> list[str]:
    script = root / "scripts" / "check_sqlglot_advisories.py"
    return _delegated("sqlglot advisories", [sys.executable, str(script), "--root", str(root)], root, runner)


def check_releasable_commit(root: Path, sha: str, api: Callable[[str], dict] | None = None) -> list[str]:
    try:
        return _load_script("release_releasable", root).releasable_problems(sha, api)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [f"releasable commit: cannot verify {sha} against GitHub ({exc})"]


def run_checks(
    root: Path,
    version: str,
    runner: Runner = run_command,
    *,
    baseline_ref: str | None = None,
    skip_upstream_freshness: bool = False,
    line: str | None = None,
    pre_tag: bool = False,
    releasable_commit: str | None = None,
    releasable_api: Callable[[str], dict] | None = None,
) -> list[str]:
    problems: list[str] = []
    if normalize_version(version) is None:
        return [f"version {version!r} is not a valid version"]
    problems += check_version_markers(root, version)
    problems += check_changelog(root, version, pre_tag=pre_tag)
    if pre_tag:
        problems += check_no_pending_fragments(root)
    problems += check_uv_lock_revision(root, runner, baseline_ref or latest_release_tag(root, before_version=version))
    problems += check_dependency_bounds(root, runner)
    if pre_tag:
        problems += check_tpcdi_digests(root, runner)
    if not skip_upstream_freshness:
        problems += check_sqlglot_upstream_freshness(root, runner, line)
        problems += check_sqlglot_advisories(root, runner)
    if releasable_commit is not None:
        problems += check_releasable_commit(root, releasable_commit, releasable_api)
    return problems


def latest_release_tag(root: Path, *, before_version: str | None = None) -> str | None:
    from packaging.version import Version

    code, output = run_command(["git", "tag", "--list", "v[0-9]*", "--sort=-v:refname"], root)
    if code != 0:
        return None
    for tag in output.splitlines():
        if _RELEASE_TAG_RE.match(tag.strip()) and (
            before_version is None or Version(tag.strip()[1:]) < Version(before_version)
        ):
            return f"refs/tags/{tag.strip()}"
    return None


def pricing_age_report(root: Path, today: date) -> list[str]:
    path = root / _PRICING_DATA
    if not path.is_file():
        return [f"  {_PRICING_DATA} not found; pricing age not reported"]
    import yaml

    provenance = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("provenance") or {}
    width = max((len(table) for table in provenance), default=0)
    lines = []
    for table in sorted(provenance):
        retrieved = (provenance[table] or {}).get("retrieved")
        try:
            age = (today - datetime.fromisoformat(retrieved).date()).days
        except (TypeError, ValueError):
            lines.append(f"  {table:<{width}}  {str(retrieved or 'unknown'):<10}  {'':>9}  UNKNOWN")
            continue
        days_left = PRICING_STALE_AFTER_DAYS - age
        if days_left < 0:
            mark = "PAST LIMIT"
        elif days_left <= PRICING_NOTICE_DAYS:
            mark = f"NEAR LIMIT ({days_left} days left)"
        else:
            mark = ""
        lines.append(f"  {table:<{width}}  {retrieved:<10}  {age:>4} days  {mark}".rstrip())
    return lines


def changelog_release_date(root: Path, version: str) -> date | None:
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = re.search(rf"^## \[{re.escape(version)}\] - (\d{{4}}-\d{{2}}-\d{{2}})\b", text, re.MULTILINE)
    if heading is None:
        return None
    try:
        return date.fromisoformat(heading[1])
    except ValueError:
        return None


def record_release_date(root: Path, version: str) -> str | None:
    from packaging.version import Version

    release = Version(version)
    if release.is_prerelease or release.is_postrelease:
        return None
    released = changelog_release_date(root, version)
    if released is None:
        return f"CHANGELOG.md has no '## [{version}] - YYYY-MM-DD' heading to take the release date from"
    path = root / RELEASE_HISTORY_PATH
    text = path.read_text(encoding="utf-8")
    table = _RELEASE_DATES_RE.search(text)
    if table is None:
        return f"{RELEASE_HISTORY_PATH.as_posix()}: RELEASE_DATES table not found"
    rows = table["rows"]
    kept = "".join(row for row in rows.splitlines(keepends=True) if f', "{release}"),' not in row)
    position = next(
        (
            row.start()
            for row in _RELEASE_ROW_RE.finditer(kept)
            if (date(int(row["year"]), int(row["month"]), int(row["day"])), Version(row["version"]))
            > (released, release)
        ),
        len(kept),
    )
    new_row = f'    (date({released.year}, {released.month}, {released.day}), "{release}"),\n'
    updated = kept[:position] + new_row + kept[position:]
    if updated != rows:
        history = text[: table.start("rows")] + updated + text[table.end("rows") :]
        path.write_text(history, encoding="utf-8", newline="\n")
    return None


def prep(root: Path, version: str, release_date: str | None, runner: Runner, section_file: Path | None = None) -> int:
    update_version = root / "scripts" / "update_version.py"
    changelog = root / "scripts" / "generate_changelog_entry.py"
    if normalize_version(version) is None:
        print(f"release-prep: invalid version {version!r}", file=sys.stderr)
        return 1
    if release_date:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", release_date):
                raise ValueError("date format")
            date.fromisoformat(release_date)
        except ValueError:
            print("release-prep: release date must be a valid YYYY-MM-DD date", file=sys.stderr)
            return 1

    compile_cmd = [sys.executable, str(changelog), "--compile-fragments", "--version", version, "--source", str(root)]
    if release_date:
        compile_cmd += ["--release-date", release_date]
    if section_file is not None:
        compile_cmd += ["--section-file", str(section_file.resolve())]
    steps: list[tuple[str, list[str]]] = [
        ("changelog fragment validation", [*compile_cmd, "--dry-run"]),
        (
            "version marker validation",
            [sys.executable, str(update_version), "--version", version, "--update-pyproject", "--dry-run"],
        ),
        (
            "version markers",
            [sys.executable, str(update_version), "--version", version, "--update-pyproject"],
        ),
        ("uv.lock", ["uv", "lock"]),
        *(
            (lock.relative_to(root).as_posix(), ["uv", "lock", "--project", lock.parent.relative_to(root).as_posix()])
            for lock in subproject_locks(root)
        ),
        ("CHANGELOG.md", compile_cmd),
    ]

    today = date.today()
    print(f"==> pricing age on {today} (normalized cost is withheld after {PRICING_STALE_AFTER_DAYS} days)")
    print("\n".join(pricing_age_report(root, today)))

    for label, argv in steps:
        print(f"==> {label}")
        code, output = runner(argv, root)
        if output:
            print(output)
        if code != 0:
            print(f"release-prep failed at: {label}", file=sys.stderr)
            print("Inspect git diff before retrying; preparation may be partial.", file=sys.stderr)
            return code or 1

    print("==> release date")
    problem = record_release_date(root, version)
    if problem:
        print(f"release-prep failed at: release date: {problem}", file=sys.stderr)
        print("Inspect git diff before retrying; preparation may be partial.", file=sys.stderr)
        return 1

    print()
    print(f"Release {version} prepared. Next:")
    print(f"  1. make release-check VERSION={version}")
    print("  2. Commit the changed files and open a normal PR against develop.")
    return 0


def select_candidate(root: Path, base_sha: str) -> tuple[bool, str, bool, bool]:
    if re.fullmatch(r"[0-9a-f]{40}", base_sha) is None:
        raise ValueError("release selection requires the full immutable event base SHA")
    code, resolved = run_command(
        ["git", "--no-replace-objects", "rev-parse", "--verify", f"{base_sha}^{{commit}}"], root
    )
    if code != 0 or resolved != base_sha:
        raise ValueError("release selection cannot resolve the exact event base")
    update_version = _load_script("update_version", root)
    changelog = _load_script("generate_changelog_entry", root)
    paths = [
        "pyproject.toml",
        "benchbox/__init__.py",
        "uv.lock",
        "CHANGELOG.md",
        *(p.as_posix() for p in update_version.DOCUMENTATION_PATHS),
    ]

    def signature(contents: dict[str, str]) -> tuple:
        project_version = tomllib.loads(contents["pyproject.toml"])["project"]["version"]
        if not isinstance(project_version, str) or not re.fullmatch(r"[0-9][A-Za-z0-9.+-]*", project_version):
            raise ValueError("release selection found an invalid project version")
        lock = tomllib.loads(contents["uv.lock"])
        packages = [p for p in lock.get("package", []) if p.get("name") == "benchbox"]
        if len(packages) != 1 or not isinstance(packages[0].get("version"), str):
            raise ValueError("release selection requires exactly one lock package version")
        if type(lock.get("version")) is not int or type(lock.get("revision")) is not int:
            raise ValueError("release selection found an invalid lock schema")
        init = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', contents["benchbox/__init__.py"])
        docs = [
            update_version.DOC_RELEASE_PATTERN.search(contents[p.as_posix()])
            for p in update_version.DOCUMENTATION_PATHS
        ]
        if init is None or any(match is None for match in docs):
            raise ValueError("release selection found a missing managed version marker")
        section = re.search(rf"^## \[{re.escape(project_version)}\][^\n]*\n", contents["CHANGELOG.md"], re.MULTILINE)
        body = changelog.section_body(contents["CHANGELOG.md"], project_version) if section else None
        return (
            project_version,
            init[1],
            *(match.group("version").rstrip(".") for match in docs),
            packages[0]["version"],
            lock["version"],
            lock["revision"],
            (section[0], body) if section else None,
        )

    baseline = {}
    for path in paths:
        code, content = run_command(["git", "--no-replace-objects", "show", f"{base_sha}:{path}"], root)
        if code != 0:
            raise ValueError(f"release selection cannot read baseline {path}")
        baseline[path] = content
    current = {path: (root / path).read_text(encoding="utf-8").strip() for path in paths}
    before, after = signature(baseline), signature(current)
    code, changed = run_command(["git", "--no-replace-objects", "diff", "--name-only", base_sha, "HEAD", "--"], root)
    if code != 0:
        raise ValueError("release selection cannot read changed enforcement inputs")
    freshness_inputs = {
        "scripts/check_sqlglot_upstream_freshness.py",
        "scripts/check_sqlglot_advisories.py",
        "scripts/sqlglot_refresh_waiver.json",
        "benchbox/_vendor/sqlglot.json",
    }
    enforcement = {
        "scripts/release_flow.py",
        "scripts/update_version.py",
        "scripts/generate_changelog_entry.py",
        "scripts/changelog_fragments.py",
        "scripts/check_dependency_bounds.py",
        "scripts/publication/check_tpcdi_digest_acceptance.py",
        "scripts/check_sqlglot_upstream_freshness.py",
        "scripts/check_sqlglot_advisories.py",
        "scripts/sqlglot_refresh_waiver.json",
        "benchbox/_vendor/sqlglot.json",
        "_project/scripts/check_uv_lock_revision.py",
        "Makefile",
        "make/build.mk",
        "make/quality.mk",
        ".github/workflows/ci.yml",
    }
    changed_paths = set(changed.splitlines())
    identity_changed = before[:-3] != after[:-3] or (before[-1] is None) != (after[-1] is None)
    freshness_required = before != after or bool(freshness_inputs.intersection(changed_paths))
    remnants_changed = changelog.changelog_problems(baseline["CHANGELOG.md"], before[0]) != (
        changelog.changelog_problems(current["CHANGELOG.md"], after[0])
    )
    selected = freshness_required or remnants_changed or bool(enforcement.intersection(changed_paths))
    return selected, after[0], freshness_required, identity_changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("prep", "check"):
        command = sub.add_parser(name)
        command.add_argument("--version", required=True, help="Release version without the leading 'v'")
        command.add_argument("--root", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    sub.choices["prep"].add_argument("--release-date", help="YYYY-MM-DD (default: today)")
    sub.choices["prep"].add_argument(
        "--section-file", type=Path, help="Hand-curated [VERSION] section body to use instead of the assembled draft"
    )
    sub.choices["check"].add_argument(
        "--skip-upstream-freshness",
        action="store_true",
        help="Skip the network-dependent upstream SQLGlot freshness check",
    )
    sub.choices["check"].add_argument(
        "--line",
        help="Protected line of the checkout (develop or release/X.Y.x); a maintenance line skips the freshness check",
    )
    sub.choices["check"].add_argument(
        "--baseline-ref", help="Lock revision baseline (default: prior final release tag)"
    )
    sub.choices["check"].add_argument(
        "--pre-tag", action="store_true", help="Also fail while any changelog.d/*.json fragment is pending"
    )
    sub.choices["check"].add_argument(
        "--releasable-commit",
        metavar="SHA",
        help="Also fail unless SHA has a successful trunk push run with a dist artifact; names the newest one",
    )
    select = sub.add_parser("select", help="Select release candidates using the immutable CI event base")
    select.add_argument("--base-sha", required=True)
    select.add_argument("--github-output", type=Path, required=True)
    select.add_argument("--root", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    if args.command == "select":
        try:
            selected, version, freshness_required, identity_changed = select_candidate(args.root, args.base_sha)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"release selection FAILED: {exc}", file=sys.stderr)
            return 1
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(
                f"release-check-needed={str(selected).lower()}\n"
                f"release-version={version}\n"
                f"upstream-freshness-required={str(freshness_required).lower()}\n"
                f"release-identity-changed={str(identity_changed).lower()}\n"
            )
        print(f"release selection: {'check required' if selected else 'unchanged release identity'}")
        return 0
    version = args.version.removeprefix("v")

    if args.command == "prep":
        return prep(args.root, version, args.release_date, run_command, args.section_file)

    problems = run_checks(
        args.root,
        version,
        baseline_ref=args.baseline_ref,
        skip_upstream_freshness=args.skip_upstream_freshness,
        line=args.line,
        pre_tag=args.pre_tag,
        releasable_commit=args.releasable_commit,
    )
    if problems:
        print(f"release-check FAILED for {version}:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"release-check OK: release content for {version} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
