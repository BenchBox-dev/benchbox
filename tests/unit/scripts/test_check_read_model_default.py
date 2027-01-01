from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import check_read_model_default as check

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT = Path("_project/scripts/explorer_pipeline/contract.py")
SITE_SOURCE = "export const MINIMUM_READ_MODEL_VERSION = 17;\nexport const LATEST_READ_MODEL_VERSION = 25;\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _write_default(root: Path, version: int, extra: str = "") -> None:
    path = root / CONTRACT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"MONEY = {version}\nEXPLORER_READ_MODEL_VERSION = MONEY\n{extra}",
        encoding="utf-8",
    )


def _repo(tmp_path: Path, base: int, head: int) -> Path:
    root = tmp_path / "repo"
    _write_default(root, base)
    _git(root, "init", "--quiet", "--no-template")
    _git(root, "add", CONTRACT.as_posix())
    _git(root, "commit", "--quiet", "--no-verify", "-m", "base")
    _write_default(root, head, "UNRELATED = 1\n")
    return root


@pytest.fixture
def requests() -> list[str]:
    return []


def _run(root: Path, requests: list[str], base_ref: str = "HEAD") -> int:
    def fetch(url: str) -> str:
        requests.append(url)
        return SITE_SOURCE

    return check.main(["--base-ref", base_ref, "--root", str(root)], fetch=fetch)


def test_raising_the_default_above_the_site_range_is_refused(
    tmp_path: Path, requests: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_repo(tmp_path, 26, 27), requests) == 1

    err = capsys.readouterr().err
    assert "from 26 to 27" in err
    assert "17 through 25" in err
    steps = err.split("Do it in this order:")[1]
    assert steps.index("selectable") < steps.index("merge that to its main branch") < steps.index("change the default")
    assert requests == [check.SITE_DEPLOY_SOURCE_URL]


@pytest.mark.parametrize(("base", "head"), [(24, 25), (26, 25), (26, 17)])
def test_a_changed_default_inside_the_site_range_passes(
    tmp_path: Path, requests: list[str], base: int, head: int
) -> None:
    assert _run(_repo(tmp_path, base, head), requests) == 0
    assert len(requests) == 1


@pytest.mark.parametrize(("base", "head"), [(17, 16), (26, 16), (27, 26)])
def test_a_lowered_default_outside_the_site_range_is_refused(
    tmp_path: Path, requests: list[str], base: int, head: int
) -> None:
    assert _run(_repo(tmp_path, base, head), requests) == 1


def test_unchanged_default_above_the_site_range_makes_no_request(tmp_path: Path, requests: list[str]) -> None:
    assert _run(_repo(tmp_path, 26, 26), requests) == 0
    assert requests == []


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("unreachable", "timed out"),
        ("export const NEWEST = 30;\n", "has no line"),
        (SITE_SOURCE.replace("= 25;", "= 25 - 1;"), "has no line"),
        (SITE_SOURCE.replace("= 17;", "= 30;"), "impossible range, 30 through 25"),
    ],
    ids=["unreachable", "renamed", "expression", "reversed"],
)
def test_changed_default_is_refused_when_the_site_range_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure: str, reason: str
) -> None:
    def fetch(url: str) -> str:
        if failure == "unreachable":
            raise check.SiteUnreadableError(f"cannot fetch {url}: timed out")
        return failure

    root = _repo(tmp_path, 24, 25)

    assert check.main(["--base-ref", "HEAD", "--root", str(root)], fetch=fetch) == 1
    err = capsys.readouterr().err
    assert "Cannot confirm that benchbox-site main reads read model 25" in err
    assert reason in err


def test_a_failed_fetch_is_reported_as_an_unreadable_site(tmp_path: Path) -> None:
    with pytest.raises(check.SiteUnreadableError, match="cannot fetch"):
        check.fetch_site_source((tmp_path / "missing.mjs").as_uri())


@pytest.mark.parametrize(
    "rebinding",
    [
        "EXPLORER_READ_MODEL_VERSION += 1",
        "if True:\n    EXPLORER_READ_MODEL_VERSION = 27",
        "EXPLORER_READ_MODEL_VERSION, OTHER = 27, 0",
        "OTHER = (EXPLORER_READ_MODEL_VERSION := 27)",
        "from os import sep as EXPLORER_READ_MODEL_VERSION",
        "globals().update(EXPLORER_READ_MODEL_VERSION=27)",
    ],
)
def test_a_contract_the_check_cannot_follow_is_an_error(
    tmp_path: Path, requests: list[str], capsys: pytest.CaptureFixture[str], rebinding: str
) -> None:
    root = _repo(tmp_path, 25, 25)
    _write_default(root, 25, f"{rebinding}\n")

    assert _run(root, requests) == 2
    assert "not a plain constant assignment" in capsys.readouterr().err
    assert requests == []


def test_an_unknown_base_is_an_error_without_a_request(tmp_path: Path, requests: list[str]) -> None:
    root = _repo(tmp_path, 26, 26)

    assert _run(root, requests, "0" * 40) == 2
    assert requests == []


def test_repository_contract_is_readable() -> None:
    source = (REPO_ROOT / CONTRACT).read_text(encoding="utf-8")

    assert check.default_version(source) >= 26


def test_pull_request_ci_runs_the_check_against_the_tested_base() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    step = next(
        step
        for step in workflow["jobs"]["ci-paths"]["steps"]
        if step.get("name") == "Check the default read model against the site deploy source"
    )

    assert "if" not in step
    assert step["env"]["EVENT_BASE_SHA"] == "${{ steps.merge-base.outputs.sha }}"
    run = step["run"]
    assert 'git show "${EVENT_BASE_SHA}:${guard}" > "$RUNNER_TEMP/read_model_default_guard.py"' in run
    assert 'python -I -S "$RUNNER_TEMP/read_model_default_guard.py" --root "$GITHUB_WORKSPACE"' in run
