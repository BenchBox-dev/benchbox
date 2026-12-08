from __future__ import annotations

import pytest

from benchbox.platforms.base.runtime_metadata import build_default_normalized_result_metadata

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _ReportingAdapter:
    platform_config = {"thread_limit": 8, "memory_limit": "12GB"}

    def effective_config_values(self) -> dict[str, int]:
        return {"thread_limit": 3}

    def get_platform_info(self, connection=None) -> dict[str, str]:
        return {"platform_name": "Reporting", "platform_type": "reporting"}


class _SilentAdapter:
    platform_config = {"thread_limit": 8}

    def get_platform_info(self, connection=None) -> dict[str, str]:
        return {"platform_name": "Silent", "platform_type": "silent"}


def test_adapter_reported_thread_count_replaces_configured_value_in_raw_config() -> None:
    metadata = build_default_normalized_result_metadata(adapter=_ReportingAdapter())

    assert metadata["platform_raw_config"]["thread_limit"] == 3
    assert metadata["platform_raw_config"]["memory_limit"] == "12GB"


def test_adapter_without_reporter_keeps_configured_values() -> None:
    metadata = build_default_normalized_result_metadata(adapter=_SilentAdapter())

    assert metadata["platform_raw_config"]["thread_limit"] == 8


def test_polars_adapter_reports_the_pool_size_it_runs_with() -> None:
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    assert PolarsDataFrameAdapter().effective_config_values() == {"thread_limit": pl.thread_pool_size()}
