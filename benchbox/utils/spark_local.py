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
        total = sum(executors.apply(index).failedTasks() for index in range(executors.size()))
    except Exception as error:
        logger.debug("Could not read Spark task attempts: %s", error)
        return None
    return total if isinstance(total, int) else None


def failed_task_attempts(session: Any, baseline: int | None) -> int | str:
    total = None if baseline is None else failed_task_total(session)
    if total is None:
        logger.warning("Could not read how many Spark task attempts failed; the result records it as not captured.")
        return NOT_CAPTURED
    failed = max(total - baseline, 0)
    if failed:
        logger.warning("Spark retried %d failed task attempts; their time is included in the results.", failed)
    return failed
