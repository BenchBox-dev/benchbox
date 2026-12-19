from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import pr_combined_tree

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO = "BenchBox-dev/BenchBox"
HEAD = "a" * 40
MERGED = "b" * 40
REFERENCE = "benchbox/core/expected_results/reference_row_counts/tpcds_obt_row_counts_sf1.json"


def _row(name: str, pin_patch: bool = False) -> str:
    return f"{name}\t\t{str(pin_patch).lower()}"


class FakeGh:
    def __init__(
        self,
        pr_files: list[str],
        develop_files: list[str],
        *,
        record: dict | None = None,
        recorded: bool = True,
    ) -> None:
        self.pr_files = pr_files
        self.develop_files = develop_files
        self.record = record if record is not None else {"base_ref": "develop", "base_sha": MERGED}
        self.recorded = recorded
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        last = cmd[-1]
        if last.endswith("/pulls/7/files"):
            return 0, "\n".join(self.pr_files)
        if "/actions/artifacts" in last:
            return 0, f"55 {HEAD}" if self.recorded else ""
        if cmd[:3] == ["gh", "run", "download"]:
            (Path(cmd[cmd.index("-D") + 1]) / pr_combined_tree.RECORD_FILE).write_text(
                json.dumps(self.record), encoding="utf-8"
            )
            return 0, ""
        if f"/compare/{MERGED}...develop" in last:
            return 0, "\n".join(self.develop_files)
        raise AssertionError(cmd)


def _refusals(gh: FakeGh) -> list[str]:
    return pr_combined_tree.combined_tree_refusals(gh, REPO, 7, HEAD, "develop")


def test_refuses_when_develop_moved_a_trigger_path_after_the_merged_base() -> None:
    gh = FakeGh([_row(REFERENCE)], [_row("benchbox/utils/datagen_contract_registry.json"), _row("README.md")])
    (reason,) = _refusals(gh)
    assert "benchbox/utils/datagen_contract_registry.json" in reason
    assert MERGED[:9] in reason
    assert "make pr-refresh" in reason


def test_refuses_when_develop_moved_the_datagen_pin_lines_only() -> None:
    gh = FakeGh([_row(REFERENCE)], [_row("uv.lock", pin_patch=True)])
    assert "uv.lock" in _refusals(gh)[0]


def test_arms_when_develop_moved_only_unrelated_paths() -> None:
    gh = FakeGh([_row(REFERENCE)], [_row("benchbox/cli/output.py"), _row("pyproject.toml"), _row("uv.lock")])
    assert _refusals(gh) == []


def test_arms_when_the_pr_touches_no_trigger_path() -> None:
    gh = FakeGh([_row("benchbox/cli/output.py"), _row("pyproject.toml")], [_row(REFERENCE)])
    assert _refusals(gh) == []
    assert not any("/actions/artifacts" in call[-1] for call in gh.calls)


def test_refuses_when_no_merged_base_is_recorded_for_the_head() -> None:
    (reason,) = _refusals(FakeGh([_row(REFERENCE)], [], recorded=False))
    assert "no datagen-combined-tree merge" in reason
    assert "make pr-refresh" in reason


def test_refuses_a_record_for_another_base_branch() -> None:
    gh = FakeGh([_row(REFERENCE)], [], record={"base_ref": "release/0.6.x", "base_sha": MERGED})
    assert len(_refusals(gh)) == 1


def test_trigger_path_matcher_covers_each_evidence_family() -> None:
    for path in (
        REFERENCE,
        "benchbox/core/expected_results/query_generation.py",
        "benchbox/utils/datagen_contract_registry.py",
        "benchbox/utils/datagen_frozen_history.py",
        "benchbox/utils/datagen_scale_evidence.py",
        "benchbox/core/tpcds_obt/catalog/queries.yaml",
        "benchbox/_binaries/SHA256MANIFEST.json",
    ):
        assert pr_combined_tree.is_trigger_path(path), path
    assert not pr_combined_tree.is_trigger_path("benchbox/core/expected_results/loader.py")


def test_a_release_line_refusal_names_its_own_base_and_refresh_step() -> None:
    assert "origin/release/0.6.x" in pr_combined_tree.refresh_step("release/0.6.x")
    assert "pr-refresh" not in pr_combined_tree.refresh_step("release/0.6.x")
    gh = FakeGh([_row(REFERENCE)], [], recorded=False)
    (reason,) = pr_combined_tree.combined_tree_refusals(gh, REPO, 7, HEAD, "release/0.6.x")
    assert "origin/release/0.6.x" in reason
    assert "pr-refresh" not in reason


PIN_LINE = '    "benchbox-datagen>=0.4.5,<0.5",\n'
LOCK_BLOCK = 'name = "benchbox-datagen"\nversion = "0.4.5"\n'
FILLER = "".join(f"# filler {n}\n" for n in range(8))


def _git(repo: Path, *args: str) -> str:
    import subprocess

    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return done.stdout


@pytest.mark.parametrize(
    ("changes", "required"),
    [
        ({"pyproject.toml": PIN_LINE.replace("0.4.5", "0.4.6") + FILLER + 'name = "x"\n'}, True),
        ({"pyproject.toml": PIN_LINE + FILLER + 'name = "y"\n'}, False),
        ({"uv.lock": LOCK_BLOCK.replace("0.4.5", "0.4.6") + FILLER + 'name = "requests"\nversion = "1"\n'}, True),
        ({"uv.lock": LOCK_BLOCK + FILLER + 'name = "requests"\nversion = "2"\n'}, False),
    ],
    ids=["pin-only", "unrelated-pyproject", "lock-only-datagen", "unrelated-lock"],
)
def test_the_ci_flag_and_the_arm_gate_decide_alike(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, str], required: bool
) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "pyproject.toml").write_text(PIN_LINE + FILLER + 'name = "x"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text(LOCK_BLOCK + FILLER + 'name = "requests"\nversion = "1"\n', encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").strip()
    for name, text in changes.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    _git(tmp_path, "commit", "-qam", "head")
    monkeypatch.chdir(tmp_path)

    ci_flag = pr_combined_tree.main(["required", base]) == 0

    rows = []
    for name in changes:
        patch = _git(tmp_path, "diff", f"{base}...HEAD", "--", name)
        rows.append(_row(name, pr_combined_tree.PIN_NAME in patch))
    gate_requires = bool(_refusals(FakeGh(rows, [], recorded=False)))

    assert ci_flag is required
    assert gate_requires is required
