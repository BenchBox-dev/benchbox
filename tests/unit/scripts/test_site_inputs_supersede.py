from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable, Sequence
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


def test_run_behind_a_newer_certified_head_with_newer_queued_run_skips_and_names_both() -> None:
    message = supersede.decide_skip(OLD, RUN, NEW, [RUN - 1, RUN + 5, RUN + 2])
    assert message is not None
    assert NEW in message
    assert str(RUN + 5) in message


def test_run_with_no_newer_certified_head_builds_even_with_newer_runs_queued() -> None:
    assert supersede.decide_skip(OLD, RUN, None, [RUN + 1]) is None


def test_run_builds_when_no_newer_run_is_queued() -> None:
    assert supersede.decide_skip(OLD, RUN, NEW, [RUN - 3, RUN - 1]) is None
    assert supersede.decide_skip(OLD, RUN, NEW, []) is None


def _trunk_rows(*shas: str) -> Callable[..., list[dict]]:
    return lambda repo, limit: [{"headSha": sha, "event": "push"} for sha in shas]


def test_newest_certified_head_ignores_an_uncompleted_develop_head() -> None:
    compared: list[str] = []

    def api(args: Sequence[str]) -> str:
        compared.append(args[1])
        return "ahead\n"

    assert supersede.newest_certified_head("o/r", OLD, api, _trunk_rows(NEW, OLD)) == NEW
    assert compared == [f"repos/o/r/compare/{OLD}...{NEW}"]


def test_newest_certified_head_is_none_for_the_run_commit_itself_or_no_runs() -> None:
    def api(args: Sequence[str]) -> str:
        raise AssertionError("no compare expected")

    assert supersede.newest_certified_head("o/r", OLD, api, _trunk_rows(OLD, NEW)) is None
    assert supersede.newest_certified_head("o/r", OLD, api, _trunk_rows()) is None


def test_newest_certified_head_skips_trunk_runs_that_were_not_pushes() -> None:
    rows = lambda repo, limit: [
        {"headSha": NEW, "event": "workflow_dispatch"},
        {"headSha": OLD, "event": "push"},
    ]
    assert supersede.newest_certified_head("o/r", OLD, lambda args: "ahead", rows) is None


def test_newest_certified_head_is_none_when_it_is_not_ahead_of_the_run_commit() -> None:
    assert supersede.newest_certified_head("o/r", OLD, lambda args: "behind", _trunk_rows(NEW)) is None


def test_observed_burst_skips_older_runs_while_develop_head_trunk_is_still_running() -> None:
    queued = [48671582040, 48674012281, 48679229139]
    certified = "7d2032fe" + "0" * 32
    assert supersede.decide_skip(OLD, 48670522180, certified, queued) is not None
    assert supersede.decide_skip(OLD, 48679229139, certified, queued) is None


def test_queued_ids_merge_queued_and_pending_runs() -> None:
    def api(args: Sequence[str]) -> str:
        status = args[args.index("--status") + 1]
        return json.dumps([{"databaseId": 7 if status == "queued" else 9}])

    assert supersede.queued_trunk_run_ids("o/r", api) == [7, 9]


def test_main_writes_skip_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    out = tmp_path / "out"
    monkeypatch.setattr(supersede, "newest_certified_head", lambda repo, core: NEW)
    monkeypatch.setattr(supersede, "queued_trunk_run_ids", lambda repo: [RUN + 1])
    code = supersede.main(["--core-sha", OLD, "--run-id", str(RUN), "--repo", "o/r"], {"GITHUB_OUTPUT": str(out)})
    assert code == 0
    assert out.read_text(encoding="utf-8") == "skip=true\n"
    assert "Skipping site-inputs" in capsys.readouterr().out
    monkeypatch.setattr(supersede, "queued_trunk_run_ids", lambda repo: [])
    out.write_text("", encoding="utf-8")
    assert supersede.main(["--core-sha", OLD, "--run-id", str(RUN), "--repo", "o/r"], {"GITHUB_OUTPUT": str(out)}) == 0
    assert out.read_text(encoding="utf-8") == "skip=false\n"
