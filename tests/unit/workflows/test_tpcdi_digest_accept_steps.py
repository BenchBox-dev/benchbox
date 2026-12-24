from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME, admitted_keys
from tests.uat.gate_summary import load_stage_plan

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
ACCEPT = "scripts/generate_corpus_rule_data.py --accept"
ACCEPTS = {
    ("ci.yml", "native-datagen-parity"),
    ("ci.yml", "tpcdi-engine"),
    ("ci.yml", "pr-uat-slice"),
    ("tpcdi-sf3-evidence.yml", "sf3-evidence"),
}
REFUSES = {
    ("seed-corpus.yml", "generate-seed-corpus"),
    ("release-v2.yml", "uat-stage1"),
    ("trunk-uat.yml", "uat-stage1"),
}


def _jobs() -> dict[tuple[str, str], dict]:
    return {
        (path.name, name): job
        for path in (ROOT / ".github" / "workflows").glob("*.yml")
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items()
    }


def _commands(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", ()))


def _sweeps_dataframe_tpcdi(job: dict) -> bool:
    if "make uat-sweep" not in _commands(job):
        return False
    admitted = {f"{platform}-df" for platform, mode in admitted_keys() if mode == EXECUTION_DATAFRAME}
    return any(
        benchmark == "tpcdi" and platform in admitted
        for config in set(re.findall(r"tests/uat/configs/[\w./-]+\.yaml", json.dumps(job)))
        for platform, benchmark, _ in load_stage_plan(ROOT / config).cells
    )


def test_every_sweep_of_dataframe_tpcdi_says_whether_it_accepts_the_checkout_digest() -> None:
    swept = {key for key, job in _jobs().items() if _sweeps_dataframe_tpcdi(job)}
    assert ("ci.yml", "pr-uat-slice") in swept
    assert swept <= ACCEPTS | REFUSES


def test_checkout_evidence_jobs_accept_the_digest_before_the_run() -> None:
    jobs = _jobs()
    for key in sorted(ACCEPTS):
        commands = _commands(jobs[key])
        runs = re.search(r"make uat-sweep|--benchmark tpcdi|test_tpcdi_concurrent", commands)
        assert runs is not None, key
        assert -1 < commands.find(ACCEPT) < runs.start(), key


def test_jobs_that_test_what_would_ship_do_not_accept() -> None:
    jobs = _jobs()
    for key in sorted(REFUSES):
        assert ACCEPT not in _commands(jobs[key]), key
