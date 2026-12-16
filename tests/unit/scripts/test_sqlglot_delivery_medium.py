from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from scripts import sqlglot_delivery as delivery
from scripts.sqlglot_delivery import DeliveryError
from tests.unit.scripts import test_sqlglot_delivery as support
from tests.unit.scripts.test_sqlglot_delivery import (
    NEW,
    NEWER,
    OLD,
    FakeRunner,
    World,
    amend_bundle,
    arm,
    reconcile,
    sh,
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
