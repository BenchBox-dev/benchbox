from __future__ import annotations

from collections.abc import Mapping

from benchbox.core.tpcdi.hooks import DELTA_ENGINE_SETTINGS, TPCDIHooks
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME


class LakeSailDataFrameTPCDIHooks(TPCDIHooks):
    platform = "lakesail"
    execution_mode = EXECUTION_DATAFRAME

    def harness_settings(self) -> Mapping[str, str | int]:
        return DELTA_ENGINE_SETTINGS
