from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"
ACCEPT = "scripts/generate_corpus_rule_data.py --accept"
TPCDI_RUN = re.compile(
    r"make uat-sweep|--benchmark[ =]+[\"']?tpcdi|benchmark: tpcdi"
    r"|compare_cross_engine\.py|check_sf3_evidence\.py|test_tpcdi_concurrent"
)
ACCEPTS = {
    ("ci.yml", "native-datagen-parity"),
    ("ci.yml", "tpcdi-engine"),
    ("ci.yml", "pr-uat-slice"),
    ("tpcdi-sf3-evidence.yml", "sf3-evidence"),
}
REQUIRES_ACCEPTED_DIGEST = {
    ("seed-corpus.yml", "generate-seed-corpus"),
    ("release-v2.yml", "uat-stage1"),
    ("trunk-uat.yml", "uat-stage1"),
}
NO_PUBLISHED_DATAFRAME_TPCDI = {
    ("ci.yml", "ci-paths"),
    ("ci.yml", "tpcdi-engine-list"),
    ("nightly-v2.yml", "throughput"),
    ("nightly-v2.yml", "throughput-cedardb"),
    ("nightly-v2.yml", "fullspec-chdb"),
    ("nightly-v2.yml", "fullspec-cedardb"),
    ("release-v2.yml", "uat-stage2"),
    ("release-v2.yml", "uat-stage3"),
    ("tpcdi-sf3-evidence.yml", "engines"),
    ("trunk-uat.yml", "uat-stage2"),
    ("trunk-uat.yml", "uat-stage3"),
}


def _jobs() -> dict[tuple[str, str], str]:
    return {
        (path.name, name): yaml.safe_dump(job, sort_keys=False, width=10**6)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items()
    }


def test_every_job_that_can_run_tpcdi_is_classified() -> None:
    found = {key for key, text in _jobs().items() if TPCDI_RUN.search(text)}
    assert found == ACCEPTS | REQUIRES_ACCEPTED_DIGEST | NO_PUBLISHED_DATAFRAME_TPCDI


def test_only_checkout_evidence_jobs_accept_the_checkout_digest() -> None:
    assert {key for key, text in _jobs().items() if ACCEPT in text} == ACCEPTS


def test_digest_is_accepted_before_the_run() -> None:
    for workflow, job in sorted(ACCEPTS):
        steps = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"][job]["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)
        runs = re.search(r"make uat-sweep|--benchmark tpcdi|test_tpcdi_concurrent", commands)
        assert runs is not None, (workflow, job)
        assert -1 < commands.find(ACCEPT) < runs.start(), (workflow, job)
