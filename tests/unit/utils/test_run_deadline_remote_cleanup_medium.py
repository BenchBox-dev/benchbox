from __future__ import annotations

import threading

import pytest

from benchbox.utils.run_deadline import (
    RunDeadline,
    arm_hard_stop,
)
from tests.unit.utils.test_run_deadline_remote_cleanup import Owner

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_the_cleanup_starts_when_the_limit_passes_before_the_hard_stop_grace_is_over() -> None:
    deadline = RunDeadline(1)
    started = threading.Event()
    hard_stopped = threading.Event()
    deadline.register_remote_cleanup(Owner(), started.set)
    disarm = arm_hard_stop(deadline, lambda _deadline: hard_stopped.set(), grace_seconds=30)
    try:
        assert started.wait(10)
        assert not hard_stopped.is_set()
    finally:
        disarm()
