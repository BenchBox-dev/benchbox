from __future__ import annotations

from pathlib import Path

import pytest

from tests.utilities.pr_repo import PrRepo, requires_make

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LINE = "release/0.5.x"


@pytest.fixture()
def work(tmp_path: Path) -> PrRepo:
    return PrRepo(tmp_path)


@requires_make
@pytest.mark.parametrize("base", ["feature/x", "main", "release", "release/0.5", "origin/develop", "release/0.5.x/x"])
def test_any_other_base_is_refused_before_anything_is_fetched(work: PrRepo, base: str) -> None:
    done = work.make("pr-open", f"BASE={base}")

    assert done.returncode == 2, done.stdout + done.stderr
    assert "BASE must be develop or a release/X.Y.x maintenance line" in done.stderr
    assert work.calls("git fetch") == []


@requires_make
def test_the_evidence_transaction_is_refused_for_a_line(work: PrRepo) -> None:
    done = work.make("pr-open", f"BASE={LINE}", "EVIDENCE=evidence.json")

    assert done.returncode == 2, done.stdout + done.stderr
    assert f"make pr-arm BASE={LINE}" in done.stderr
    assert work.calls("git fetch") == []


@requires_make
def test_a_line_base_is_fetched_and_the_branch_point_is_checked_against_it(work: PrRepo) -> None:
    done = work.make("pr-open", f"BASE={LINE}")

    assert work.calls("git fetch") == [f"git fetch origin {LINE} --quiet"]
    assert done.returncode == 2, done.stdout + done.stderr
    assert f"HEAD conflicts with origin/{LINE}" in done.stderr
    assert "origin/develop" not in done.stderr


@requires_make
@pytest.mark.parametrize("assignments", [[], ["BASE=develop"], ["BASE="]])
def test_develop_stays_the_default_base(work: PrRepo, assignments: list[str]) -> None:
    done = work.make("pr-open", *assignments)

    assert work.calls("git fetch") == ["git fetch origin develop --quiet"]
    assert done.returncode == 2, done.stdout + done.stderr
    assert "HEAD conflicts with origin/develop" in done.stderr


@requires_make
@pytest.mark.parametrize("flags", [("DRAFT=1", "READY=1"), ("DRAFT=1", "EVIDENCE=proof.json"), ("DRAFT=yes",)])
def test_conflicting_draft_request_stops_before_publication(work: PrRepo, flags: tuple[str, ...]) -> None:
    done = work.make("pr-open", *flags)
    assert done.returncode == 2
    assert "DRAFT" in done.stderr
    assert not work.calls("git fetch")
    assert not work.calls("git push")


@requires_make
@pytest.mark.parametrize("flag", ["DRAFT=1", "DRAFT=0"])
def test_requested_draft_still_requires_verified_publication(work: PrRepo, flag: str) -> None:
    work.set_remote_branch("develop")
    done = work.make("pr-open", flag)
    assert done.returncode == 0, done.stdout + done.stderr
    assert work.calls("python3 scripts/preflight_receipt.py verify")
    assert work.calls("python3 scripts/local_review.py")
    (publication,) = work.calls("python3 scripts/pr_open_rest.py")
    assert ("--draft" in publication.split()) == (flag == "DRAFT=1")
    assert not work.calls("make -s pr-arm ")


@requires_make
def test_the_recipe_takes_every_base_dependent_value_from_the_validated_base(work: PrRepo) -> None:
    base_sha = work.set_remote_branch(LINE)
    work.set_remote_branch("develop", {"develop_only.txt": "d\n"})

    done = work.make("pr-open", f"BASE={LINE}", "READY=1")

    assert done.returncode == 0, done.stdout + done.stderr
    expected = {
        "changelog_fragments.py": f"--release-base-sha {base_sha}",
        "preflight_receipt.py verify": f"--base-ref origin/{LINE}",
        "local_review.py": f"--base-ref origin/{LINE} --trusted-ref origin/{LINE}",
        "pr_open_rest.py": f"--base {LINE}",
    }
    for script, argument in expected.items():
        (call,) = work.calls(f"python3 scripts/{script}")
        assert argument in call
    for target in ("pr-conflict-scan", "pr-arm "):
        (call,) = work.calls(f"make -s {target}")
        assert f"BASE={LINE}" in call
    assert not [line for line in work.calls() if "develop" in line]
