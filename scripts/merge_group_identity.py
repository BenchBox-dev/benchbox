from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO = "BenchBox-dev/BenchBox"
_BASE_REF = "refs/heads/develop"
_SHA = re.compile(r"[0-9a-f]{40}")
_QUEUE_REF = re.compile(r"refs/heads/gh-readonly-queue/develop/pr-([1-9][0-9]{0,9})-([0-9a-f]{40})")


class IdentityError(ValueError):
    pass


@dataclass(frozen=True)
class _Group:
    number: int
    ref: str
    head: str
    base: str

    @classmethod
    def from_event(cls, event: Any, context: Mapping[str, str]) -> _Group:
        try:
            group = event["merge_group"]
            ref, head, base = group["head_ref"], group["head_sha"], group["base_sha"]
            match = _QUEUE_REF.fullmatch(ref)
            if (
                context["GITHUB_EVENT_NAME"] == "merge_group"
                and event["action"] == "checks_requested"
                and event["repository"]["full_name"] == context["GITHUB_REPOSITORY"] == _REPO
                and group["base_ref"] == _BASE_REF
                and match
                and _SHA.fullmatch(head)
                and _SHA.fullmatch(base)
                and match[2] == base
                and head == context["GITHUB_SHA"] != base
                and ref == context["GITHUB_REF"]
                and (number := int(match[1])) < 2**31
            ):
                return cls(number, ref, head, base)
        except (KeyError, TypeError):
            pass
        raise IdentityError("Not an exact develop merge_group checks_requested event")


@dataclass(frozen=True)
class HoldSubject:
    number: int
    labels: tuple[str, ...]


def _read(path: str) -> Any:
    try:
        response = subprocess.run(
            ["gh", "api", "--hostname", "github.com", f"repos/{_REPO}/{path}"],
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(response.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise IdentityError("Cannot read live GitHub merge group or pull request data") from exc


def _matches_live_ref(ref: str, sha: str) -> bool:
    live = _read(f"git/ref/{ref.removeprefix('refs/')}")
    return live["ref"] == ref and live["object"]["type"] == "commit" and live["object"]["sha"] == sha


def resolve_hold_subject(event: Any, context: Mapping[str, str]) -> HoldSubject:
    group = _Group.from_event(event, context)
    try:
        candidate = _read(f"git/commits/{group.head}")
        parents = candidate["parents"]
        if (
            candidate["sha"] != group.head
            or not isinstance(parents, list)
            or len(parents) != 1
            or parents[0]["sha"] != group.base
        ):
            raise IdentityError("Merge group is not the single-parent candidate for the requested develop base")
        pr = _read(f"pulls/{group.number}")
        if (
            pr["number"] != group.number
            or pr["state"] != "open"
            or pr["draft"] is not False
            or pr["base"]["repo"]["full_name"] != _REPO
            or pr["base"]["ref"] != "develop"
            or pr["base"]["sha"] != group.base
            or not _SHA.fullmatch(pr["head"]["sha"])
        ):
            raise IdentityError("Live pull request does not match the merge group target")
        nodes = pr["labels"]
        if not isinstance(nodes, list):
            raise IdentityError("Live pull request labels are incomplete")
        labels = tuple(node["name"] for node in nodes)
        if any(not isinstance(label, str) or not label for label in labels):
            raise IdentityError("Live pull request labels are incomplete")
        if not _matches_live_ref(_BASE_REF, group.base) or not _matches_live_ref(group.ref, group.head):
            raise IdentityError("Live refs do not match the requested merge group")
    except (KeyError, TypeError) as exc:
        raise IdentityError("GitHub returned incomplete merge group or pull request data") from exc
    return HoldSubject(group.number, labels)


def main() -> int:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pr = resolve_hold_subject(event, os.environ)
        if any(label.lower() == "no-auto-merge" for label in pr.labels):
            raise IdentityError(
                f"PR #{pr.number} carries the durable hold label 'no-auto-merge'. Only the owner releases it."
            )
    except IdentityError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (KeyError, OSError, ValueError):
        print("::error::Cannot read the merge_group event payload", file=sys.stderr)
        return 1
    print(f"PR #{pr.number}: no durable hold label.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
