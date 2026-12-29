from __future__ import annotations

import logging
from typing import Any

from benchbox.core.execution_engine import NOT_CAPTURED

LOCAL_TASK_ATTEMPTS = 4

logger = logging.getLogger(__name__)


def local_master(threads: int | str = "*") -> str:
    return f"local[{threads},{LOCAL_TASK_ATTEMPTS}]"


def failed_task_total(session: Any) -> int | None:
    try:
        context = session.sparkContext._jsc.sc()
        context.listenerBus().waitUntilEmpty()
        executors = context.statusStore().executorList(False)
        size = executors.size()
        if not size:
            return None
        total = sum(executors.apply(index).failedTasks() for index in range(size))
    except Exception as error:
        logger.debug("Could not read Spark task attempts: %s", error)
        return None
    return total if isinstance(total, int) else None


def failed_task_attempts(session: Any, baseline: int | None) -> int | str:
    total = None if baseline is None else failed_task_total(session)
    if baseline is None or total is None or total < baseline:
        logger.warning("Could not read how many Spark task attempts failed; the result records it as not captured.")
        return NOT_CAPTURED
    failed = total - baseline
    if failed:
        logger.warning("Failed Spark task attempts during this run: %d", failed)
    return failed
