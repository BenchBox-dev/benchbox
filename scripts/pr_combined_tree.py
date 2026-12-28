#!/usr/bin/env python3

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path


class CombinedTreeError(ValueError):
    pass


Runner = Callable[[list[str]], tuple[int, str]]

TEST_FILES = (
    "tests/unit/core/expected_results/test_row_count_references.py",
    "tests/unit/core/expected_results/test_row_count_reference_guard.py",
    "tests/unit/core/expected_results/test_row_count_references_medium.py",
    "tests/unit/core/expected_results/test_structural_bounds.py",
    "tests/unit/core/expected_results/test_stream_checks.py",
    "tests/unit/core/results/test_stream_check_schema.py",
    "tests/unit/core/results/test_datagen_pin_verified.py",
    "tests/unit/core/results/test_unverified_query_generator.py",
    "tests/unit/core/results/test_public_admission_rule.py",
    "tests/unit/core/ssb/test_ssb_native_references.py",
    "tests/unit/utils/test_datagen_contract_registry.py",
)
TRIGGER_RE = re.compile(
    r"^(benchbox/core/expected_results/"
    r"|benchbox/utils/datagen_(contract|contract_registry|frozen_history|scale_evidence|backend|version)\.(py|json)$"
    r"|benchbox/core/tpcds/c_tools\.py$"
    r"|benchbox/core/tpcds_obt/catalog/"
    r"|benchbox/_binaries/"
    r"|benchbox/core/validation/(stream_checks|query_validation)\.py$"
    r"|benchbox/core/publishing/admission\.py$"
    r"|benchbox/core/results/(comparison_identity|corpus_rule|corpus_rule_data|query_execution|query_status"
    r"|submit_classification|schema|schema_policy)\.(py|json)$"
    r"|scripts/pr_combined_tree\.py$" + "".join(f"|{re.escape(path)}$" for path in TEST_FILES) + ")"
)
PIN_FILES = frozenset({"pyproject.toml", "uv.lock"})
PIN_NAME = "benchbox-datagen"
ARTIFACT_PREFIX = "datagen-combined-tree-base"
RECORD_FILE = "merged-base.json"
COMPARE_FILE_LIMIT = 300
PATCH_LIMIT = 20000
FILES_JQ = (
    f'.[] | [.filename, (.previous_filename // ""), ((.patch == null) or ((.patch | length) > {PATCH_LIMIT}) '
    f'or (.patch | contains("{PIN_NAME}")))] | @tsv'
)
COMPARE_FILES_JQ = FILES_JQ.replace(".[]", ".files[]", 1)


def is_trigger_path(path: str) -> bool:
    return bool(TRIGGER_RE.match(path))


def refresh_step(base: str) -> str:
    if base == "develop":
        return (
            "run make pr-refresh to merge the current develop (it stops before the push, because the merged tree has "
            "no preflight receipt), then make pr-preflight, then make pr-open, which pushes and starts CI on the new head"
        )
    return f"merge origin/{base} into the branch and push, which starts CI on the new head"


def trigger_paths(rows: Iterable[tuple[str, str, bool]]) -> list[str]:
    found: set[str] = set()
    for filename, previous, pin_patch in rows:
        for name in (filename, previous):
            if name and (is_trigger_path(name) or (name in PIN_FILES and pin_patch)):
                found.add(name)
    return sorted(found)


def _rows(text: str) -> list[tuple[str, str, bool]]:
    rows = []
    for line in text.splitlines():
        if line.strip():
            fields = line.split("\t")
            rows.append((fields[0], fields[1] if len(fields) > 1 else "", len(fields) > 2 and fields[2] == "true"))
    return rows


def _listed_paths(run: Runner, endpoint: str, jq: str, what: str) -> list[str]:
    code, out = run(["gh", "api", "--paginate", "--jq", jq, endpoint])
    if code != 0:
        raise CombinedTreeError(f"cannot {what}: {out.strip()[:200]}")
    rows = _rows(out)
    if len(rows) >= COMPARE_FILE_LIMIT and "/compare/" in endpoint:
        return [f"at least {COMPARE_FILE_LIMIT} files"]
    return trigger_paths(rows)


def _git(args: list[str]) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", check=False)
    if done.returncode != 0:
        raise CombinedTreeError(f"git {' '.join(args[:2])} failed: {done.stderr.strip()[:200]}")
    return done.stdout


def _pin_unsafe(patch: str) -> bool:
    return len(patch) > PATCH_LIMIT or PIN_NAME in patch


def _hunks(diff: str) -> str:
    start = diff.find("@@")
    return diff[start:] if start >= 0 else ""


def local_rows(base_sha: str) -> list[tuple[str, str, bool]]:
    names = [name for name in _git(["diff", "--name-only", "--no-renames", f"{base_sha}...HEAD"]).splitlines() if name]
    return [
        (name, "", name in PIN_FILES and _pin_unsafe(_hunks(_git(["diff", f"{base_sha}...HEAD", "--", name]))))
        for name in names
    ]


WORKFLOW_PATH = ".github/workflows/ci.yml"
JOB_NAME = "datagen-combined-tree"
RUN_JQ = r'[.path, .event, ([.pull_requests[]?.number | tostring] | join(","))] | @tsv'


def _api(run: Runner, jq: str, endpoint: str, what: str) -> str:
    code, out = run(["gh", "api", "--jq", jq, endpoint])
    if code != 0:
        raise CombinedTreeError(f"cannot {what}: {out.strip()[:200]}")
    return out


def _run_refusal(run: Runner, repo: str, number: int, run_id: str) -> str | None:
    fields = _api(run, RUN_JQ, f"repos/{repo}/actions/runs/{run_id}", f"read run {run_id}").strip().split("\t")
    path, event, pulls = (fields + ["", "", ""])[:3]
    if path.split("@", 1)[0] != WORKFLOW_PATH:
        return f"run {run_id} is not a {WORKFLOW_PATH} run"
    if event != "pull_request":
        return f"run {run_id} is a {event or 'non-pull-request'} run, not a pull_request run"
    if str(number) not in pulls.split(","):
        return f"run {run_id} does not belong to PR #{number}"
    conclusions = _api(
        run,
        f'.jobs[] | select(.name == "{JOB_NAME}") | .conclusion // "none"',
        f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100",
        f"read the jobs of run {run_id}",
    ).split()
    if conclusions != ["success"]:
        return f"the {JOB_NAME} job of run {run_id} did not succeed ({', '.join(conclusions) or 'not found'})"
    return None


def _recorded_base(run: Runner, repo: str, number: int, head: str) -> tuple[dict | None, str | None]:
    name = f"{ARTIFACT_PREFIX}-{number}-{head}"
    listing = _api(
        run,
        r'.artifacts[] | select(.expired | not) | "\(.workflow_run.id) \(.workflow_run.head_sha)"',
        f"repos/{repo}/actions/artifacts?name={name}&per_page=20",
        f"look up the merged-base record of {head[:9]}",
    )
    candidates = [fields[0] for fields in (line.split() for line in listing.splitlines()) if fields[1:] == [head]]
    if not candidates:
        return None, None
    problems = []
    for run_id in candidates:
        refusal = _run_refusal(run, repo, number, run_id) if run_id.isdigit() else f"run id {run_id!r} is invalid"
        if refusal:
            problems.append(refusal)
            continue
        with tempfile.TemporaryDirectory(prefix="pr-arm-combined-tree-") as scratch:
            code, out = run(["gh", "run", "download", run_id, "--repo", repo, "-n", name, "-D", scratch])
            path = Path(scratch) / RECORD_FILE
            if code != 0 or not path.is_file():
                raise CombinedTreeError(f"cannot download the merged-base record of {head[:9]}: {out.strip()[:200]}")
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                record = None
        if isinstance(record, dict):
            return record, None
        problems.append(f"the merged-base record of run {run_id} is unreadable")
    return None, f"no trusted merged-base record exists for {head[:9]}: {'; '.join(problems)}"


def combined_tree_refusals(run: Runner, repo: str, number: int, head: str, base: str) -> list[str]:
    touched = _listed_paths(
        run, f"repos/{repo}/pulls/{number}/files", FILES_JQ, f"list the files changed by PR #{number}"
    )
    if not touched:
        return []
    refresh = refresh_step(base)
    record, problem = _recorded_base(run, repo, number, head)
    sha = str(record.get("base_sha")) if record else ""
    if problem or not record or record.get("base_ref") != base or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return [
            problem
            or f"no datagen-combined-tree merge of {base} is recorded for {head[:9]}, and this PR changes "
            f"{', '.join(touched[:4])}; {refresh}"
        ]
    moved = _listed_paths(
        run,
        f"repos/{repo}/compare/{sha}...{base}",
        COMPARE_FILES_JQ,
        f"compare {base} with the merged base {sha[:9]}",
    )
    if not moved:
        return []
    named = ", ".join(moved[:8]) + (f" and {len(moved) - 8} more" if len(moved) > 8 else "")
    return [
        f"{base} changed datagen reference, contract or pin paths after the combined-tree check merged it at "
        f"{sha[:9]}: {named}; this PR changes {', '.join(touched[:4])}, so the check no longer covers the "
        f"combination; {refresh}"
    ]


def main(argv: list[str]) -> int:
    try:
        if argv == ["tests"]:
            print("\n".join(TEST_FILES))
            return 0
        if len(argv) != 2 or argv[0] != "required":
            print("usage: pr_combined_tree.py required <base-sha> | tests", file=sys.stderr)
            return 2
        print("true" if trigger_paths(local_rows(argv[1])) else "false")
        return 0
    except Exception as exc:
        print(f"pr_combined_tree: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
