from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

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
def requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return SITE_SOURCE.encode()

    def urlopen(request: Any, **kwargs: Any) -> Response:
        seen.append(request.full_url)
        return Response()

    monkeypatch.setattr(check.urllib.request, "urlopen", urlopen)
    return seen


def _run(root: Path) -> int:
    return check.main(["--base-ref", "HEAD", "--root", str(root)])


def test_raising_the_default_above_the_site_range_is_refused(
    tmp_path: Path, requests: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_repo(tmp_path, 26, 27)) == 1

    err = capsys.readouterr().err
    assert "from 26 to 27" in err
    assert "17 through 25" in err
    steps = err.split("Do it in this order:")[1]
    assert steps.index("selectable") < steps.index("deploy the site") < steps.index("change the default")
    assert requests == [check.SITE_CONTRACT_URL]


@pytest.mark.parametrize(("base", "head"), [(24, 25), (27, 26)])
def test_supported_default_or_rollback_passes(tmp_path: Path, requests: list[str], base: int, head: int) -> None:
    assert _run(_repo(tmp_path, base, head)) == 0
    assert len(requests) == 1


def test_default_below_the_site_range_is_refused(tmp_path: Path, requests: list[str]) -> None:
    assert _run(_repo(tmp_path, 17, 16)) == 1


def test_unchanged_default_above_the_site_range_makes_no_request(tmp_path: Path, requests: list[str]) -> None:
    assert _run(_repo(tmp_path, 26, 26)) == 0
    assert requests == []


@pytest.mark.parametrize("failure", ["unreachable", "renamed"])
def test_changed_default_is_refused_when_the_site_range_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    def fetch(url: str) -> str:
        if failure == "unreachable":
            raise check.SiteUnreadableError(f"cannot fetch {url}: timed out")
        return "export const NEWEST = 30;\n"

    monkeypatch.setattr(check, "fetch_site_source", fetch)

    assert _run(_repo(tmp_path, 24, 25)) == 1
    assert "Cannot confirm that benchbox-site main reads read model 25" in capsys.readouterr().err


def test_an_unknown_base_is_an_error_without_a_request(tmp_path: Path, requests: list[str]) -> None:
    root = _repo(tmp_path, 26, 26)

    assert check.main(["--base-ref", "0" * 40, "--root", str(root)]) == 2
    assert requests == []


def test_repository_contract_is_readable() -> None:
    source = (REPO_ROOT / CONTRACT).read_text(encoding="utf-8")

    assert check.default_version(source) >= 26


def test_pull_request_ci_runs_the_check_against_the_tested_base() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    step = next(
        step
        for step in workflow["jobs"]["ci-paths"]["steps"]
        if step.get("name") == "Check the default read model against the live site"
    )

    assert "if" not in step
    assert step["env"]["EVENT_BASE_SHA"] == "${{ steps.merge-base.outputs.sha }}"
    assert step["run"] == 'python scripts/check_read_model_default.py --base-ref "$EVENT_BASE_SHA"'
