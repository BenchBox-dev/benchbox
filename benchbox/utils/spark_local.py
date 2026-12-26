from __future__ import annotations

import logging
from typing import Any

LOCAL_TASK_ATTEMPTS = 4

logger = logging.getLogger(__name__)


def local_master(threads: int | str = "*") -> str:
    return f"local[{threads},{LOCAL_TASK_ATTEMPTS}]"


def warn_retried_tasks(session: Any) -> None:
    try:
        context = session.sparkContext._jsc.sc()
        context.listenerBus().waitUntilEmpty()
        executors = context.statusStore().executorList(False)
        failed = sum(executors.apply(index).failedTasks() for index in range(executors.size()))
    except Exception as error:
        logger.debug("Could not read Spark task attempts: %s", error)
        return
    if isinstance(failed, int) and failed > 0:
        logger.warning(
            "%d Spark task attempt(s) failed in this session. A failed task is run again, up to the attempt limit "
            "of the Spark master, and the time of every failed attempt is included in the measured times.",
            failed,
        )
