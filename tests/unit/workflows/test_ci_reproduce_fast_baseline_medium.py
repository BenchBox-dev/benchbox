from __future__ import annotations

import pytest

from tests.unit.workflows.test_ci_reproduce_fast_baseline import GATED_JOBS, jobs, steps

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_the_attesting_jobs_and_the_aggregate_cannot_fail_open() -> None:
    tooling = jobs()["tooling"]
    assert "continue-on-error" not in tooling
    for step in tooling["steps"]:
        assert "continue-on-error" not in step, step.get("name")
    for name in GATED_JOBS:
        assert "continue-on-error" not in jobs()[name], name
        for step in steps(name):
            assert "continue-on-error" not in step, step.get("name")
            assert "|| true" not in step.get("run", ""), step.get("name")
