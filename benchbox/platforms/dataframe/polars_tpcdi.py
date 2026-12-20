from __future__ import annotations

from benchbox.core.tpcdi.hooks import TPCDIHooks


class PolarsTPCDIHooks(TPCDIHooks):
    platform = "polars"
