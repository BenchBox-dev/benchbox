from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = ROOT / "scripts/site_inputs_supersede.py"

spec = importlib.util.spec_from_file_location("site_inputs_supersede_test", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
supersede = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = supersede
spec.loader.exec_module(supersede)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

OLD = "a" * 40
NEW = "b" * 40
RUN = 1000


def test_run_behind_develop_with_newer_queued_run_skips_and_names_the_newer_head() -> None:
    message = supersede.decide_skip(OLD, RUN, NEW, [RUN - 1, RUN + 5, RUN + 2])
    assert message is not None
    assert NEW in message
    assert str(RUN + 5) in message


def test_run_on_the_newest_head_builds_even_with_other_runs_queued() -> None:
    assert supersede.decide_skip(OLD, RUN, OLD, [RUN + 1]) is None


def test_run_behind_develop_builds_when_no_newer_run_is_queued() -> None:
    assert supersede.decide_skip(OLD, RUN, NEW, [RUN - 3, RUN - 1]) is None
    assert supersede.decide_skip(OLD, RUN, NEW, []) is None


def test_run_builds_when_develop_head_has_no_successful_trunk_run_to_build_from() -> None:
    assert supersede.decide_skip(OLD, RUN, NEW, [RUN + 1], head_builds=False) is None


def test_head_builds_only_with_a_successful_trunk_push_run_for_that_commit() -> None:
    assert supersede.head_will_build("o/r", NEW, lambda repo, commit: [{"headSha": NEW}])
    assert not supersede.head_will_build("o/r", NEW, lambda repo, commit: [])


def test_queued_ids_merge_queued_and_pending_runs() -> None:
    def api(args: Sequence[str]) -> str:
        status = args[args.index("--status") + 1]
        return json.dumps([{"databaseId": 7 if status == "queued" else 9}])

    assert supersede.queued_trunk_run_ids("o/r", api) == [7, 9]


def test_trunk_head_rejects_a_non_sha_answer() -> None:
    with pytest.raises(supersede.site_inputs_parent.ParentResolutionError):
        supersede.trunk_head("o/r", lambda args: "not-a-sha")


def test_main_writes_skip_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    out = tmp_path / "out"
    monkeypatch.setattr(supersede, "trunk_head", lambda repo: NEW)
    monkeypatch.setattr(supersede, "queued_trunk_run_ids", lambda repo: [RUN + 1])
    monkeypatch.setattr(supersede, "head_will_build", lambda repo, head: True)
    code = supersede.main(["--core-sha", OLD, "--run-id", str(RUN), "--repo", "o/r"], {"GITHUB_OUTPUT": str(out)})
    assert code == 0
    assert out.read_text(encoding="utf-8") == "skip=true\n"
    assert "Skipping site-inputs" in capsys.readouterr().out
    monkeypatch.setattr(supersede, "queued_trunk_run_ids", lambda repo: [])
    out.write_text("", encoding="utf-8")
    assert supersede.main(["--core-sha", OLD, "--run-id", str(RUN), "--repo", "o/r"], {"GITHUB_OUTPUT": str(out)}) == 0
    assert out.read_text(encoding="utf-8") == "skip=false\n"
