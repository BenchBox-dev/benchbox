from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import sqlglot_delivery as delivery
from scripts.sql_execution_gate import gate
from scripts.sql_execution_gate.engines import ENGINE_CLASSES
from scripts.sqlglot_delivery import DeliveryError
from tests.unit.scripts import test_sqlglot_delivery as support
from tests.unit.scripts.test_sqlglot_delivery import (
    NEW,
    NEWER,
    OLD,
    FakeRunner,
    World,
    adoption_translating,
    amend_bundle,
    arm,
    reconcile,
    sh,
    translation_change,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

world = support.world
published = support.published


def test_writer_requires_the_original_plan_and_independent_report_without_rerunning_it(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    prepared = world.tmp / "prepared"
    binding = delivery.verify_prepared(world.config, prepared, world.clone, world.expected_plan, world.reporter)
    with pytest.raises(DeliveryError, match="independently verified"):
        world.publish(binding="")
    with pytest.raises(DeliveryError, match="plan or base changed"):
        world.publish(binding=binding, expected_plan="")
    assert not world.api.mutations and world.remote_branches() == ["develop"]
    assert world.publish(binding=binding)["outcome"] == "created"


@pytest.mark.parametrize("refused", [False, True])
def test_reconcile_uses_the_merged_pin_even_without_a_publishable_plan(world: World, refused: bool) -> None:
    if refused:
        world.deliver(OLD, 9, wheel=world.build(OLD, dirty=True))
    assert world.plan()["state"] == ("exception" if refused else "current")
    world.api.add_pull(41, f"chore/sqlglot-{OLD}", "1" * 40, digest=world.pin["sha256"])
    world.api.add_pull(42, "chore/sqlglot-30.23.0.1", "2" * 40)
    world.api.add_pull(43, "chore/sqlglot-30.23.0.10", "3" * 40)
    world.api.add_pull(44, f"chore/sqlglot-{OLD}-retry1", "4" * 40, author="human")
    assert [action["number"] for action in reconcile(world, dry_run=True)] == [41, 42]
    assert not world.api.mutations
    reconcile(world)
    assert [pull["number"] for pull in world.api.pulls if pull["state"] == "open"] == [43, 44]
    commit = world.api.branch_sha("develop")
    comments = world.api.mutated("POST")
    assert len(comments) == 2 and all(commit in body["body"] and OLD in body["body"] for _, _, body in comments)
    assert not reconcile(world)


def test_manual_merge_after_preparation_stops_publication(world: World) -> None:
    world.deliver(NEW, 2)
    prepared = world.prepare()
    sh(world.clone, "git", "push", "origin", f"{prepared['head']}:refs/heads/develop")
    assert world.publish()["outcome"] == "already-current"
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_manual_adoption_opened_during_push_prevents_duplicate_pr(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivered = world.deliver(NEW, 2)
    world.prepare()
    original = delivery.git

    def racing_git(clone: Path, *args: str, **kwargs: Any) -> str:
        result = original(clone, *args, **kwargs)
        if args[0] == "push":
            world.api.add_pull(41, "chore/adopt-sqlglot-" + NEW, "1" * 40, author="human")
            world.api.pin_changes["1" * 40] = {"version": NEW, "sha256": delivered["sha256"]}
        return result

    monkeypatch.setattr(delivery, "git", racing_git)
    assert world.publish()["outcome"] == "occupied"
    assert not world.api.mutations and len(world.api.pulls) == 1


@pytest.mark.parametrize("moment", ["before", "after"])
def test_a_branch_moved_around_pull_request_creation_is_a_failure(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    if moment == "before":
        original_head = delivery.remote_head
        heads = iter([original_head, lambda *args: "f" * 40])
        monkeypatch.setattr(delivery, "remote_head", lambda *args: next(heads)(*args))
        with pytest.raises(DeliveryError, match="moved before its pull request opened"):
            world.publish()
        assert not world.api.mutated("POST")
        return
    original = world.api.create

    def moved(body: Mapping[str, Any]) -> dict[str, Any]:
        created = original(body)
        world.api.pull(created["number"])["head"]["sha"] = created["head"]["sha"] = "e" * 40
        return created

    monkeypatch.setattr(world.api, "create", moved)
    with pytest.raises(DeliveryError, match="opened on a moved branch"):
        world.publish()


@pytest.mark.parametrize(
    ("path", "message"),
    [
        (delivery.BASELINE, "baseline differs"),
        (delivery.LICENSE_NOTICE, "notice differs"),
        (delivery.fragment_for(NEW), "changelog differs"),
        (delivery.PIN, "pin differs"),
    ],
)
def test_metadata_tampering_is_rejected_even_with_a_matching_artifact_digest(
    world: World, path: str, message: str
) -> None:
    world.deliver(NEW, 2)
    prepared = world.prepare()
    changed = world.clone / path
    if path == delivery.LICENSE_NOTICE:
        changed.write_bytes(b"wrong license")
    else:
        data = json.loads(changed.read_bytes())
        if path == delivery.BASELINE:
            data["cases"].append({"expected": "altered"})
        elif path == delivery.PIN:
            data["namespace"] = "unverified"
        else:
            data["entries"][0]["text"] = "unverified change"
        changed.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    amend_bundle(world, prepared, changed)
    with pytest.raises(DeliveryError, match=message):
        world.publish()
    with pytest.raises(DeliveryError, match=message):
        world.publish(binding=delivery.prepared_digest(world.tmp / "prepared"))
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_a_replaced_wheel_with_the_original_pin_is_refused(world: World) -> None:
    world.deliver(NEW, 2)
    prepared = world.prepare()
    pin = json.loads((world.clone / delivery.PIN).read_bytes())
    archive = (world.clone / delivery.PIN).with_name(pin["archive"])
    archive.write_bytes(b"not the verified wheel")
    amend_bundle(world, prepared, archive)
    with pytest.raises(DeliveryError, match="bundled wheel differs"):
        world.publish()
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_arm_preserves_a_stale_pull_without_rearming_it(published: World) -> None:
    head = published.api.pulls[0]["head"]["sha"]
    sh(published.clone, "git", "push", "origin", f"{head}:refs/heads/develop")
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed"
    assert not runner.calls and not published.api.mutations


def test_arm_rechecks_a_manual_merge_during_the_trunk_gate(published: World) -> None:
    pull = published.api.pulls[0]

    def merge(live: dict[str, Any]) -> None:
        sh(published.clone, "git", "push", "origin", f"{live['head']['sha']}:refs/heads/develop")

    published.api.on_read[pull["number"]] = [None, merge]
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed"
    assert [call["script"] for call in runner.calls] == ["trunk_revert.py"]


@pytest.mark.parametrize(
    "name", [delivery.PLAN_FILE, delivery.PULL_REQUEST_FILE, delivery.BUNDLE_FILE, delivery.TRANSLATION_FILE]
)
def test_publication_rejects_artifact_changes_after_verification(world: World, name: str) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    prepared = world.tmp / "prepared"
    binding = delivery.verify_prepared(world.config, prepared, world.clone, world.expected_plan, world.reporter)
    with (prepared / name).open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(DeliveryError, match="independently verified"):
        world.publish(binding=binding)
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_an_open_pull_request_for_a_suppressed_pair_is_closed_by_reconcile_and_does_not_block_the_next(
    world: World,
) -> None:
    old = world.deliver(NEW, 2)
    world.prepare()
    world.publish()
    suppressed = world.api.pulls[0]["number"]
    world.deliver(NEWER, 3)
    world.use_config(suppressed=[{"version": NEW, "sha256": old["sha256"], "reason": "reverted"}])
    world.reset()
    world.prepare()
    assert world.publish()["outcome"] == "created"
    assert world.api.pull(suppressed)["state"] == "open"
    assert [action["number"] for action in reconcile(world)] == [suppressed]
    assert world.api.pull(suppressed)["state"] == "closed"


def evidence_section(body: str) -> str:
    return body.split(delivery.EVIDENCE_HEADING)[1].split(delivery.TRANSLATION_HEADING)[0]


@pytest.mark.parametrize("engine", sorted(engine.name for engine in ENGINE_CLASSES))
def test_the_ci_gate_command_fails_when_an_engine_counted_as_executing_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], engine: str
) -> None:
    workflow = yaml.safe_load((delivery.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    commands = [step.get("run", "") for step in workflow["jobs"]["sql-execution-evidence"]["steps"]]
    assert "make sql-execution-gate" in commands
    for candidate in ENGINE_CLASSES:
        monkeypatch.setattr(candidate, "available", staticmethod(lambda name=candidate.name: name != engine))
    monkeypatch.setattr(gate, "emit_queries", lambda *args: pytest.fail("the gate ran without a required engine"))

    assert gate.main([]) == 1
    assert engine in capsys.readouterr().err


def test_a_change_only_on_an_engine_expected_to_fail_the_query_is_held(world: World) -> None:
    pull = adoption_translating(
        world,
        translation_change("datafusion", "tpchavoc", "8_v1"),
        translation_change("datafusion,duckdb", "tpchavoc", "4_v7"),
        translation_change("datafusion", "tpchavoc", "1_v1"),
    )
    section = evidence_section(pull["body"])
    assert "`8_v1`" in section and "`4_v7`" not in section and "`1_v1`" not in section
    assert arm(world, FakeRunner())[0]["outcome"] == "not-armed"
    assert pull["labels"] == [{"name": delivery.HOLD_LABEL}]


def test_failed_and_removed_translations_are_held_even_on_an_executed_engine(world: World) -> None:
    failed = translation_change("duckdb", "tpch", "*")
    failed["after"] = "<RuntimeError: bulk translation failed>"
    removed = translation_change("duckdb", "tpch", "1")
    removed["after"] = None
    pull = adoption_translating(world, failed, removed)
    section = evidence_section(pull["body"])
    assert "`*`" in section and "`1`" in section
    assert arm(world, FakeRunner())[0]["outcome"] == "not-armed"
    assert pull["labels"] == [{"name": delivery.HOLD_LABEL}]


def test_every_unexecuted_query_is_listed_in_the_evidence_section(world: World) -> None:
    queries = [str(number) for number in range(1, 61)]
    pull = adoption_translating(
        world,
        *(
            translation_change(platform, "clickbench", query)
            for platform in ("bigquery", "redshift")
            for query in queries
        ),
    )
    section = evidence_section(pull["body"])
    assert "`bigquery`, `redshift`" in section
    assert all(f"`{query}`" in section for query in queries)


def test_an_adoption_with_too_many_unexecuted_queries_to_list_is_not_opened(world: World) -> None:
    with pytest.raises(DeliveryError, match="too many to list"):
        adoption_translating(
            world, *(translation_change("bigquery", "clickbench", f"{number:06d}") for number in range(4000))
        )
    assert not world.api.mutations


@pytest.mark.parametrize(("armed", "disarm_fails_once"), [(False, False), (True, False), (True, True)])
def test_an_adoption_without_a_coverage_record_is_held_and_disarmed(
    published: World, armed: bool, disarm_fails_once: bool
) -> None:
    pull = published.api.pulls[0]
    pull["body"] = pull["body"].replace(',"unexecuted":0', "")
    pull["auto_merge"] = {"merge_method": "squash"} if armed else None
    calls: list[list[str]] = []

    def runner(args: list[str], cwd: object = None, env: object = None) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, int(disarm_fails_once and len(calls) == 1), "", "unavailable")

    published.api.mutations.clear()
    assert arm(published, runner, dry_run=True)[0]["outcome"] == "not-armed"
    assert not published.api.mutations and not calls
    if disarm_fails_once:
        with pytest.raises(DeliveryError, match="auto-merge could not be disabled"):
            arm(published, runner)
        assert pull["labels"] == [{"name": delivery.HOLD_LABEL}]
    assert arm(published, runner)[0]["outcome"] == "not-armed"
    assert pull["labels"] == [{"name": delivery.HOLD_LABEL}]
    assert len(published.api.mutations) == 1
    disarm = ["gh", "pr", "merge", "--repo", support.CONSUMER, "--disable-auto", str(pull["number"])]
    assert calls == [disarm] * (int(armed) + int(disarm_fails_once))
