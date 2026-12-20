from __future__ import annotations

from collections.abc import Mapping

from benchbox.core.tpcdi.hooks import TPCDIHooks

DELTA_ENGINE_WORKER_THREADS = 2


class PolarsTPCDIHooks(TPCDIHooks):
    platform = "polars"

    def harness_settings(self) -> Mapping[str, str | int]:
        return {"TOKIO_WORKER_THREADS": DELTA_ENGINE_WORKER_THREADS}
