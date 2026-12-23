from __future__ import annotations

from collections.abc import Mapping

from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME

DELTA_ENGINE_WORKER_THREADS = 2


class PolarsTPCDIHooks(TPCDIHooks):
    platform = "polars"
    execution_mode = EXECUTION_DATAFRAME

    def harness_settings(self) -> Mapping[str, str | int]:
        return {"TOKIO_WORKER_THREADS": DELTA_ENGINE_WORKER_THREADS}
