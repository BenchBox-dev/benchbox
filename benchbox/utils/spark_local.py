from __future__ import annotations

import logging
from typing import Any

LOCAL_TASK_ATTEMPTS = 4

logger = logging.getLogger(__name__)


def local_master(threads: int | str = "*") -> str:
    return f"local[{threads},{LOCAL_TASK_ATTEMPTS}]"


def failed_task_attempts(session: Any) -> int:
    try:
        context = session.sparkContext._jsc.sc()
        context.listenerBus().waitUntilEmpty()
        executors = context.statusStore().executorList(False)
        failed = sum(executors.apply(index).failedTasks() for index in range(executors.size()))
    except Exception as error:
        logger.debug("Could not read Spark task attempts: %s", error)
        return 0
    if not isinstance(failed, int) or failed <= 0:
        return 0
    logger.warning("Spark retried %d failed task attempts; their time is included in the results.", failed)
    return failed
